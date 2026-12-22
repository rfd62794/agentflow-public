"""The suite-summary parsers and the [verify.recipes] machinery, split out of
verify.py when it reached the 600-line architecture ratchet (2026-10-02). The
names stay importable from `agentflow_loop.verify` - it re-exports every one it
still uses - so `verify.recipe_for`, `verify.stage_counts`, `verify.counts_of`,
`verify.failures_of` and `verify.Recipe` all keep working for callers and for
the tests that monkeypatch them on the verify module.

`counts_of`/`failures_of`/`stage_counts` read pytest and vitest summary text
into counts and named steps. `Recipe`/`recipe_for`/`_run_recipe` run a repo's
configured setup/build/test command lists step-by-step in the prepared
worktree; pass_rule "all" - the only rule today - means every step must exit 0.
"""

from __future__ import annotations

import math
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path

from agentflow_loop import heavy_test_slot, secret_redact, verify_xdist
from agentflow_loop import resource_sampler_io

_COUNT_RE = {k: re.compile(rf"(\d+) {k}") for k in ("passed", "failed", "skipped", "error")}
_FAILED_ID_RE = re.compile(r"^(?:FAILED|ERROR) (\S+)", re.MULTILINE)

_STAGE_RE = re.compile(r"^== (?P<name>.+?) ==\s*$", re.MULTILINE)
_VITEST_TESTS_RE = re.compile(r"^\s*Tests\s+(?P<body>.+?)\s*\(\d+\)\s*$", re.MULTILINE)
_VITEST_PART_RE = re.compile(r"(\d+) (passed|failed|skipped|todo)")
_FINAL_OK_RE = re.compile(r"^All checks passed", re.MULTILINE)
_FINAL_FAIL_RE = re.compile(r"^FAILED: (?P<stage>.+?) \(exit (?P<code>-?\d+)\)", re.MULTILINE)


def counts_of(output: str) -> dict:
    """The last pytest summary's counts; a count pytest omitted is 0 when any count parsed."""
    found = {k: (int(m[-1]) if (m := r.findall(output or "")) else None)
             for k, r in _COUNT_RE.items()}
    if all(v is None for v in found.values()):
        return {}
    return {k: v or 0 for k, v in found.items()}


def failures_of(output: str) -> list[str]:
    return sorted(set(_FAILED_ID_RE.findall(output or "")))


_SKIP_LINE_RE = re.compile(r"^SKIPPED \[(\d+)\] \S+?: (.*)$", re.MULTILINE)
_SKIP_ROW_RE = re.compile(r"^SKIPPED \[(\d+)\] (\S+?): (.*)$", re.MULTILINE)
_SUMMARY_HEAD_RE = re.compile(r"^=+ short test summary info =+[ \t\r]*$", re.MULTILINE)
# pytest's closing line, with or without the `=` rule (-q drops it).
_SUMMARY_END_RE = re.compile(r"^(?:=+ )?\d+ [a-z]+.* in \d+(?:\.\d+)?s\b", re.MULTILINE)


def _summary_blocks(output: str):
    """The text of each complete `short test summary info` section."""
    for head in _SUMMARY_HEAD_RE.finditer(output):
        end = _SUMMARY_END_RE.search(output, head.end())
        if end:
            yield output[head.end():end.start()]


def honest_counts(output: str, counts: dict, *, windows: bool | None = None) -> dict:
    """Counts with Windows-only skips taken out when the suite ran off Windows.

    A test marked `windows_only` (directive_queue_mcp.platform_skips) skips off win32
    with a reason starting `windows-only:`; that skip is the contract (the test ran on
    Windows), not an unexplained one, so it does not count against the 0-skipped floor.
    Any other skip still counts. A Windows run and a run with no `-rs` lines change nothing.
    Only lines inside pytest's summary section are read, and more excused skips than
    were counted excuses none. This is still text the test process writes: it stops stray
    lines, not test code that sets out to forge a whole summary (review is that guard).
    """
    on_windows = os.name == "nt" if windows is None else windows
    if on_windows or not counts or not counts.get("skipped"):
        return counts
    honest = sum(int(n) for block in _summary_blocks(output or "")
                 for n, why in _SKIP_LINE_RE.findall(block)
                 if why.startswith("windows-only:"))
    if not honest or honest > counts["skipped"]:
        return counts
    return {**counts, "skipped": counts["skipped"] - honest}


def skip_floor_reason(output: str, skipped: int, *, limit: int = 3) -> str:
    """The 0-skipped floor reason, naming the skips that count against it.

    `N skipped (the floor is 0 skipped)` alone sent every Linux verify reader
    hunting through the log (two `neither tofu nor terraform is installed` skips
    on a host missing an approved CLI read as unexplained). The summary's
    non-`windows-only:` SKIPPED lines are appended - `where: reason` with a
    `[n]` count when pytest folded several - up to `limit`, then `+K more`.
    `windows-only:` lines are never named (honest_counts already excused them
    off Windows), so a run whose counted skips are all windows-only keeps the
    bare reason byte for byte - verify_cloud_evidence.accept matches it exactly.
    """
    base = f"{skipped} skipped (the floor is 0 skipped)"
    rows = [(int(n), where, why.strip())
            for block in _summary_blocks(output or "")
            for n, where, why in _SKIP_ROW_RE.findall(block)
            if not why.startswith("windows-only:")]
    if not rows:
        return base
    shown = [f"{where}: {why}" + (f" [{n}]" if n > 1 else "")
             for n, where, why in rows[:limit]]
    more = f"; +{len(rows) - limit} more" if len(rows) > limit else ""
    return f"{base}: {'; '.join(shown)}{more}"


def stage_counts(output: str) -> tuple[dict, list[dict]]:
    """A multi-stage script's counts: `== <Stage> ==` markers split the output; each stage's
    pytest summary (counts_of) or vitest `Tests  N passed | M skipped (T)` line is read on its
    own and the totals summed. ({}, []) when the output has no stage markers, so a caller
    falls back to counts_of unchanged. The per-stage list feeds Report.steps."""
    marks = list(_STAGE_RE.finditer(output or ""))
    if not marks:
        return {}, []
    total = {"passed": 0, "failed": 0, "skipped": 0, "error": 0}
    steps: list[dict] = []
    seen_any = False
    for i, m in enumerate(marks):
        body = output[m.end():(marks[i + 1].start() if i + 1 < len(marks) else len(output))]
        counts = counts_of(body)
        if not counts:
            vt = _VITEST_TESTS_RE.findall(body)
            if vt:
                counts = {"passed": 0, "failed": 0, "skipped": 0, "error": 0}
                for part in vt:                       # the build test's own Tests line too
                    for n, key in _VITEST_PART_RE.findall(part):
                        if key in counts:
                            counts[key] += int(n)
        step = {"name": m.group("name").strip(), "counts": counts or None}
        steps.append(step)
        if counts:
            seen_any = True
            for k in total:
                total[k] += int(counts.get(k, 0))
    return (total if seen_any else {}), steps


@dataclass
class Recipe:
    """A per-repo verify recipe ([verify.recipes.<repo>] in agentflow.toml): ordered
    setup/build/test command lists run step-by-step in the prepared worktree, each step
    through the same `_run` a flat agentflow.check string goes through. pass_rule "all" -
    the only rule today - means every step must exit 0; the shape leaves room for a future
    "parsed" rule that reads counts_of. timeouts maps a generated step name
    ("setup 1", "build 1", "test 1", ...) to seconds; "default" carries the recipe-level
    timeout_s, and a step with neither falls back to verify()'s timeout (DEFAULT_TIMEOUT_S).
    governor is the recipe's [verify.recipes.<repo>.governor] override (Verify_
    Suite_Governor): "off" opts the suite out of the runtime governor entirely,
    a dict overlays [verify.governor] for this recipe; anything else is ignored."""
    setup: list[str]
    build: list[str]
    test: list[str]
    pass_rule: str = "all"
    timeouts: dict[str, int] | None = None
    governor: object = None


def recipe_for(repo_root, git=None) -> Recipe | None:
    """The install's [verify.recipes.<repo folder name>] as a Recipe, or None when the
    install has no agentflow_loop config (or none loads) or names no recipe for this
    repo - the same fail-soft posture admission._load_settings takes. `git` is accepted
    for signature parity with suite_for; the recipe comes from config, not the repo."""
    try:
        from agentflow_loop import config as loop_config
        settings = loop_config.load()
    except Exception:                                                    # noqa: BLE001
        return None
    # The key is the checkout's folder name; resolve() so `--repo .`
    # matches [verify.recipes.<folder>] instead of looking up "".
    entry = (settings.verify.get("recipes") or {}).get(
        Path(repo_root).resolve().name)
    if not isinstance(entry, dict):
        return None
    timeouts = {str(k): int(v) for k, v in (entry.get("timeouts") or {}).items()}
    if entry.get("timeout_s") is not None:
        timeouts["default"] = int(entry["timeout_s"])
    return Recipe(setup=[str(c) for c in entry.get("setup") or []],
                  build=[str(c) for c in entry.get("build") or []],
                  test=[str(c) for c in entry.get("test") or []],
                  pass_rule=str(entry.get("pass_rule", "all")),
                  timeouts=timeouts or None,
                  governor=entry.get("governor"))


def _step_timeout(recipe: Recipe, name: str, default: int) -> int:
    t = recipe.timeouts or {}
    return int(t.get(name) or t.get("default") or default)


TIMED_OUT = "<timed out>"  # verify_setup_env._run's marker on a killed suite run
#: The suite governor's kill marker, appended by the same _run instead of
#: `<timed out>` (Verify_Suite_Governor): machine pressure killed the suite -
#: a hold outcome like queue_timeout, never a code verdict.
RESOURCE_KILL_RE = re.compile(r"<resource-kill:\s*(?P<why>.+?)>\s*$",
                              re.MULTILINE)
_ELAPSED_RE = re.compile(r"timed out after (\d+(?:\.\d+)?)s")
_PROGRESS_RE = re.compile(r"\[\s*(\d+)%\]")

#: Item 4's cap on the measured default: 1.5x a previous successful run,
#: never past three hours - a runaway history must not grow the limit forever.
#: Raised 7200 -> 10800 for Verify_Lane_Tick_Budget (a.2): the 77b9e292 full
#: pass under contention finished at 7060 s - 1.5x headroom lands past the old
#: cap - and the install-global lane lock (a.1) now makes hidden overlaps
#: impossible, so a three-hour measured ceiling is safe to grant.
MEASURED_LIMIT_CAP_S = 10800


def _num(v) -> int | float:
    f = float(v)
    return int(f) if f == int(f) else f


def progress_of(lines) -> int | None:
    """The last pytest `[ NN%]` progress marker in the captured output, else
    None - the tail of a killed suite usually carries at least one. Only
    lines BEFORE the `<timed out>` kill line count: anything after it is not
    the suite's progress."""
    lines = list(lines or [])
    if TIMED_OUT in lines:
        lines = lines[:len(lines) - 1 - lines[::-1].index(TIMED_OUT)]
    for line in reversed(lines):
        m = _PROGRESS_RE.search(line)
        if m:
            return int(m.group(1))
    return None


def timeout_reason(lines, limit_s, never_judged: bool = False) -> str:
    """`timed out after <N>s (limit <L>s) at ~<P>% progress; process tree killed`
    - <N> from the runner's own `timed out after Ns` note when the tail carries
    it (else the limit itself), <P> the last progress marker; the progress
    clause drops entirely when no marker was captured."""
    elapsed = None
    for line in lines or []:
        m = _ELAPSED_RE.search(line)
        if m:
            elapsed = m.group(1)
    n = _num(elapsed) if elapsed is not None else _num(limit_s)
    return (f"timed out after {n}s (limit {_num(limit_s)}s)"
            + (f" at ~{pct}% progress" if (pct := progress_of(lines)) is not None
               else "")
            + "; process tree killed"
            + ("; the suite never judged the branch" if never_judged else ""))


def measured_limit(repo: str, settings, default_s: int = 0, *,
                   tier: str = "full", records=None, cpu_pct=None,
                   run_records=None) -> int | None:
    """Item 4's measured default - and, under `[verify.adaptive] enabled`, the
    P3 scaled version of it.

    Legacy path (adaptive off): max(default_s, 1.5x the newest usable
    full-tier green duration the verify ledger records for `repo`), capped
    at MEASURED_LIMIT_CAP_S - never BELOW the default passed in. Usable = a
    result record, tier full, safe, NOT cached (a cache hit's duration is
    the lookup, not a run), duration a finite number > 0; a corrupt newest
    one returns None. None when no usable record exists - the plain default
    then stands. Fail-open like recipe_for.

    Adaptive path: verify_adaptive.scaled_measured_limit - p90 of the last
    `history_runs` green durations for (repo, tier), scaled by the share of
    the box the suite can expect now, clamped to [default_s, limit_cap_s].
    `records`/`run_records`/`cpu_pct` are the test seams for the suite-
    results ledger, the resource-runs ledger, and the load reading."""
    from agentflow_loop import verify_adaptive      # lazy: it imports us
    if records is None:
        try:
            from agentflow_loop import verify_lane_requests
            ledger = verify_lane_requests.default_ledger(settings)
            records = ledger.read() if ledger is not None else []
        except Exception:                                                # noqa: BLE001
            return None
    if verify_adaptive.enabled(verify_adaptive.config_for(settings)):
        if run_records is None:
            try:
                from pathlib import Path
                state_dir = getattr(settings, "state_dir", None)
                run_records = resource_sampler_io.read_records(
                    resource_sampler_io.runs_path(
                        Path(state_dir))) if state_dir else []
            except Exception:                                            # noqa: BLE001
                run_records = []
        return verify_adaptive.scaled_measured_limit(
            records, repo, tier, default_s, cpu_pct=cpu_pct,
            run_records=run_records,
            cfg=verify_adaptive.config_for(settings))
    for rec in reversed(records):
        if not isinstance(rec, dict) or rec.get("type") != "result" \
                or rec.get("repo") != repo or rec.get("safe") is not True \
                or (rec.get("tier") or "full") != "full" or rec.get("cached"):
            continue
        d = rec.get("duration_s")
        if isinstance(d, bool) or not isinstance(d, (int, float)) \
                or not math.isfinite(d) or d <= 0:
            return None                      # the newest green record is corrupt
        return max(int(default_s), min(MEASURED_LIMIT_CAP_S, int(d * 1.5 + 0.5)))
    return None


def suite_limit(recipe, timeout: int, repo: str, settings, default_s: int,
                tier: str = "full") -> tuple[int, str]:
    """(limit_s, why): the ceiling the suite actually runs under, for the
    printed line and the `timed out after Ns (limit Ls)` reason. A recipe's
    own timeout_s first, then a caller's explicit timeout, then the measured
    default (item 4 - load-scaled for `tier` under [verify.adaptive]), else
    the plain default. Per-step [verify.recipes.<name>.timeouts.<step>]
    entries still override inside _run_recipe."""
    timeouts = getattr(recipe, "timeouts", None) or {}
    if "default" in timeouts:
        return int(timeouts["default"]), "recipe timeout_s"
    limit = int(timeout)
    if limit != int(default_s):
        return limit, "explicit"
    measured = measured_limit(repo, settings, default_s, tier=tier)
    if measured is not None:
        return measured, "measured - scaled from recent green runs" \
            if _adaptive_on(settings) else \
            "measured - 1.5x the last successful full-tier run"
    return limit, "default"


def _adaptive_on(settings) -> bool:
    try:
        from agentflow_loop import verify_adaptive
        return verify_adaptive.enabled(verify_adaptive.config_for(settings))
    except Exception:                                                    # noqa: BLE001
        return False


def _disk_admit() -> tuple[bool, str]:
    """The disk admission guard's "venv" check (Disk_Admission_Guard_Directive),
    consulted before a recipe's setup stage builds a worktree venv. Fail-open
    like recipe_for: an unreadable guard or config is never a recipe failure."""
    try:
        from agentflow_loop import config as loop_config, disk_guard
        return disk_guard.admit(loop_config.load(), "venv")
    except Exception:                                                    # noqa: BLE001
        return True, ""


#: A recipe command may spell its xdist worker count `{workers}` (usually
#: `-n {workers}`); _run_recipe fills it from the smart worker decision. A
#: command without it runs exactly as written.
WORKERS_PLACEHOLDER = "{workers}"
#: Likewise `{shards}`: _run_recipe fills it once per run with the shard
#: plugin flags (`-p directive_queue_mcp.testing_shard --shards N`, N capped
#: by the worker decision) when [verify] shards > 1 and the worktree ships
#: the plugin, else "" - the command then runs exactly as written. Without
#: it a recipe's flat test command can never reach the shard path, which is
#: how [verify] shards stayed dark on installs whose repo has a recipe.
SHARDS_PLACEHOLDER = "{shards}"


def _resolve_workers(rep) -> int:
    """The `{workers}` count for this recipe run: verify.worker_decision over the
    install's settings (cores minus the reserve, live CPU load, free RAM, power
    mode), resolved once per run through the verify module so a monkeypatch there
    lands. The count and the one-line reason go on rep (suite_workers /
    workers_why) exactly as the flat-suite path records them. Fail soft: settings
    that cannot load, or a decision that raises, resolve to 1."""
    from agentflow_loop import verify
    try:
        d = verify.worker_decision(verify._load_settings())
        n = max(1, int(d["workers"]))
        why = verify._workers_why(d) or f"{n} ({d.get('source') or 'no settings'})"
    except Exception:                                                    # noqa: BLE001
        n, why = 1, "1 (settings unavailable)"
    rep.suite_workers, rep.workers_why = n, why
    return n


def _configured_shards() -> int:
    """[verify] shards as configured, before the worker cap; 1 when off or
    unreadable. The warning check's cheap read - no worker_decision."""
    try:
        from agentflow_loop import verify, verify_suite
        return verify_suite.shard_count(verify._load_settings())
    except Exception:                                                    # noqa: BLE001
        return 1


def _resolve_shards(tree) -> str:
    """The `{shards}` expansion for this recipe run: verify_suite's shard
    flags when the install sets [verify] shards > 1 and the worktree ships
    directive_queue_mcp.testing_shard, else "". The count is capped by the
    same worker decision the default suite uses; a repo without the plugin
    (or shards off) expands to nothing and the command runs as written.
    Fail soft like _resolve_workers: unresolvable settings give ""."""
    try:
        from agentflow_loop import verify, verify_suite
        settings = verify._load_settings()
        workers = max(1, int(verify.worker_decision(settings)["workers"]))
        n, _why = verify_suite.shards_decision(settings, tree, workers)
        if n > 1 and verify_suite.has_shard_plugin(tree):
            return (verify_suite.SHARD_FLAGS.format(n=n)
                    + verify_suite.durations_flags(tree, settings))
    except Exception:                                                    # noqa: BLE001
        pass
    return ""


def _run_recipe(seams, recipe: Recipe, tree, timeout: int, rep) -> int:
    """setup -> build -> test, one step at a time in the prepared worktree; pass_rule
    "all" stops at the first non-zero exit. rep.steps gets one record per step actually
    run (plus "counts" when the step's output parses as a pytest summary); returns the
    last step's exit code. A disk-guard refusal is a failed "setup 0" step carrying
    the reason text, not a crash. A `{workers}` placeholder in any command is filled
    once per run by _resolve_workers and `{shards}` by _resolve_shards ("" when the
    repo cannot shard); the step record carries the command as run."""
    from agentflow_loop import verify_adaptive      # lazy: it imports us
    if recipe.setup:
        ok, why = _disk_admit()
        if not ok:
            rep.steps.append({"name": "setup 0", "command": "disk-guard admit",
                              "code": 1, "seconds": 0.0})
            rep.reasons.append(f"step 'setup 0' exited 1: {why}")
            return 1
    workers = (_resolve_workers(rep)
               if any(WORKERS_PLACEHOLDER in c
                      for c in (*recipe.setup, *recipe.build, *recipe.test)) else None)
    shards = (_resolve_shards(tree)
              if any(SHARDS_PLACEHOLDER in c
                     for c in (*recipe.setup, *recipe.build, *recipe.test)) else None)
    if shards is None and _configured_shards() > 1:
        # shards > 1 configured but no command opts in: the run is silently
        # serial otherwise - warn loudly (a hard failure would break installs
        # mid-config) and let it proceed unsharded.
        name = str(rep.suite_cmd).partition(":")[2] or Path(tree).name
        print(f"verify: [verify] shards is set but recipe {name} has no "
              "{shards} placeholder - the suite runs unsharded", flush=True)
    if workers is None and not rep.workers_why:
        # A bare-pytest recipe with no -n/{workers} is serial by design -
        # the commands run exactly as written; the workers line says so.
        hint = verify_xdist.serial_recipe_hint(tree, recipe.test)
        if hint:
            rep.workers_why = hint
    for stage, commands in (("setup", recipe.setup), ("build", recipe.build),
                            ("test", recipe.test)):
        for i, command in enumerate(commands, 1):
            if workers is not None:
                command = command.replace(WORKERS_PLACEHOLDER, str(workers))
            if shards is not None:
                command = command.replace(SHARDS_PLACEHOLDER, shards)
            name = f"{stage} {i}"
            t0 = time.monotonic()
            step_limit = _step_timeout(recipe, name, timeout)
            try:
                code, out = seams.run(command, tree, step_limit)
            except heavy_test_slot.HeavySlotTimeout as exc:
                # The machine's one suite slot never freed - a queue wait,
                # not a verdict on the diff (same clause as verify._verify).
                rep.steps.append({"name": name, "command": command, "code": None,
                                  "seconds": round(time.monotonic() - t0, 1)})
                rep.queue_timeout = True
                rep.reasons.append(
                    f"timeout (queue wait): {type(exc).__name__}: {exc}")
                return 1
            except Exception as exc:                                    # noqa: BLE001
                # an exception escaping _run is an outcome too - the runner
                # died, so the step's exit never arrived
                rep.steps.append({"name": name, "command": command, "code": None,
                                  "seconds": round(time.monotonic() - t0, 1)})
                rep.reasons.append(f"runner crashed: {type(exc).__name__}: {exc}")
                return 1
            # The runner's kill lands as a trailing <timed out> line in the
            # step's output (verify_setup_env._run); a recipe run never goes
            # through verify_failure_evidence.keep, so the marker is mirrored
            # into rep.tail here - the verify lane's timeout backoff reads it
            # exactly as on the flat-suite path.
            lines = (out or "").splitlines()
            step = {"name": name, "command": command, "code": code,
                    "seconds": round(time.monotonic() - t0, 1)}
            counts = counts_of(out)
            if counts:
                step["counts"] = counts
                for k, v in counts.items():
                    rep.counts[k] = rep.counts.get(k, 0) + v
            rep.failures += [f for f in failures_of(out) if f not in rep.failures]
            rep.steps.append(step)
            kill_reason = verify_adaptive.kill_marker_strict(lines)
            if kill_reason is not None:
                rep.tail = secret_redact.redact_lines(lines)[-60:]
                rep.timed_out, rep.timeout_s = True, step_limit
                rep.kill_reason = kill_reason
                rep.progress_pct = progress_of(lines)
                rep.projected_total_s = \
                    verify_adaptive.projected_total_of(lines)
                rep.projection_warn = \
                    verify_adaptive.warn_marker(lines) or ""
                rep.reasons.append(verify_adaptive.kill_reason_text(
                    lines, step_limit, kill_reason,
                    adaptive=verify_adaptive.enabled(
                        verify_adaptive.install_config())))
                return code or 1
            # The governor's kill marker sits beside <timed out> in the same
            # tail (verify_setup_env._run writes exactly one): mirrored into
            # rep.tail and rep.resource_kill so the lane holds it like a
            # queue wait - machine pressure, never a code verdict.
            kill = RESOURCE_KILL_RE.search(out or "")
            if kill is not None:
                rep.tail = secret_redact.redact_lines(lines)[-60:]
                rep.resource_kill = True
                rep.resource_kill_reason = kill.group("why").strip()
                rep.reasons.append(f"resource-kill: {rep.resource_kill_reason}")
                return code or 1
            if code != 0 and recipe.pass_rule == "all":
                rep.tail = secret_redact.redact_lines(lines)[-80:]
                rep.failures_total = len(rep.failures)
                rep.reasons.append(f"step {name!r} exited {code}")
                return code
    return 0
