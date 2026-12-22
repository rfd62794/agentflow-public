"""The xdist calibration run: a bounded sample of a repo's suite, serial then
` -p xdist -n N`, in a throwaway worktree, behind worker_decision, heavy_gate's
lease and heavy_test_slot's slot (a refusal is "held, try next pass", never a
record change). Every seam is injectable; it never edits the repo or config."""

from __future__ import annotations

import functools
import shutil
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from agentflow_loop import (default_base, heavy_gate, heavy_test_slot, verify_deps,
                            verify_recipe, verify_reports, verify_setup_env,
                            verify_workers, verify_xdist, xdist_calibration)

MAX_CALIBRATE_WORKERS = 4
#: A pending repo whose calibration cannot run (no manifest, worktree/uv sync
#: failure, nothing collected) is stamped `tried_at` and skipped by run_pending
#: this long: it blocks no other repo and never re-syncs every idle pass.
RETRY_COOLDOWN_S = 24 * 3600


def _key(settings, name, default):
    try:
        cfg = getattr(settings, "verify", None) or {}
        return type(default)(cfg.get(name, default))
    except (TypeError, ValueError, AttributeError):
        return default


def _unchanged(rec, reason, *, repo=None, log=None, **extra) -> dict:
    """A guard's answer: the record unchanged + reason; nothing written."""
    out = {"enabled": False, "pending": False,
           **(rec if isinstance(rec, dict) else {}), "reason": reason, **extra}
    if log:
        log(f"xdist-calibrate {repo}: off: {reason}")
    return out


def _stuck(state_dir, repo, rec, reason, log, now=None, **extra) -> dict:
    """Cannot run here: stamp a pending record's `tried_at`, decide nothing."""
    if isinstance(rec, dict) and rec.get("pending"):
        xdist_calibration.save(state_dir, repo, {
            **rec, "tried_at": time.time() if now is None else float(now)})
    return _unchanged(rec, reason, repo=repo, log=log, **extra)


def _record(state_dir, repo, rec, head, tests, files, diff, reason, log, *,
            enabled=False, n=0, serial_s=0.0, parallel_s=0.0,
            recommendation="", error=False) -> dict:
    """Build + save the decided record, log the one line; `error` (runner
    crash/timeout) rides only the returned dict, for the CLI's exit code."""
    record = {"enabled": enabled, "reason": reason, "n": n, "tests": tests,
              "serial_s": round(serial_s, 1), "parallel_s": round(parallel_s, 1),
              "sample_files": files,
              "diff": list(diff)[:10], "head": head, "pending": False,
              "recommendation": recommendation or (rec or {}).get("recommendation", ""),
              "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    xdist_calibration.save(state_dir, repo, record)
    log(f"xdist-calibrate {repo}: {'enabled' if enabled else 'off'}: {reason}")
    return {**record, "error": True} if error else record


def _finish(repo_root, state_dir, settings, seams, d, rec, log, now) -> dict:
    """The worktree half of calibrate, inside the lease and slot."""
    from agentflow_loop import verify
    repo_root, repo = Path(repo_root), Path(repo_root).name
    clock = getattr(seams, "clock", None) or time.monotonic
    timeout = verify._tier_timeout_default(settings, "full")
    ref = f"{verify_reports._remote(repo_root, repo)}/{default_base.resolve_base(repo_root)}"
    code, out = seams.git(repo_root, "rev-parse", "--verify", "-q", ref)
    head = out.strip().splitlines()[0] if code == 0 and out.strip() else ""
    tree = Path(tempfile.mkdtemp(prefix="agentflow-verify-", dir=repo_root.resolve().parent))
    temps = []
    try:
        code, out = seams.git(repo_root, "worktree", "add", "--detach", "-f",
                              str(tree), head or ref)
        if code != 0:
            return _stuck(state_dir, repo, rec, "could not create a worktree: "
                          f"{str(out).strip()[:200]}", log, now, error=True)
        try:
            code, out = verify_setup_env.env_prepare(seams, tree)
            if code != 0:
                return _stuck(state_dir, repo, rec, "uv sync failed in the "
                              "calibrate worktree: " + str(out).strip()[-200:],
                              log, now, error=True)
            prefix = verify_deps.repo_prefix(repo_root)
            code, out = seams.run(verify_deps.suite_with_prefix(
                "uv run pytest --collect-only -q -p no:cacheprovider", prefix), tree, timeout)
            total, ids = xdist_calibration.collect_of(out)
            tests = total if total is not None else len(ids)
            files = xdist_calibration.sample_files(ids, _key(
                settings, "xdist_calibrate_max_tests", xdist_calibration.DEFAULT_MAX_TESTS))
            if not files:
                return _stuck(state_dir, repo, rec, "no tests collected", log, now, error=True)
            run_base = verify_deps.suite_with_prefix(
                "uv run pytest -q -p no:cacheprovider -rA", prefix)
            n = min(int(d["workers"]), MAX_CALIBRATE_WORKERS)
            timings, outcomes = {}, {}
            for name, extra in (("serial", ""), ("parallel", f" -p xdist -n {n}")):
                temps.append(verify._suite_basetemp(tree))
                cmd = (f"{run_base}{extra} --basetemp={temps[-1].as_posix()}"
                       f" {' '.join(files)}")
                t0 = clock()
                try:
                    code, out = seams.run(cmd, tree, timeout)
                    fail = (f"{name} run timed out ({timeout}s)" if
                            verify_recipe.TIMED_OUT in (out or "").splitlines() else "")
                    if not fail and not xdist_calibration.outcomes_of(out):
                        # killed by the governor before -rA wrote a summary:
                        # no evidence either way, so decide nothing - stay
                        # pending and retry after the cooldown.
                        return _stuck(state_dir, repo, rec,
                                      f"{name} run produced no per-test output "
                                      f"(exit {code})", log, now, error=True)
                except Exception as exc:                             # noqa: BLE001
                    fail = f"runner crashed: {type(exc).__name__}: {exc}"
                if fail:                  # never "identical"; the CLI exits 1
                    return _record(state_dir, repo, rec, head, tests, files, {},
                                   fail, log, error=True)
                timings[name] = clock() - t0
                outcomes[name] = xdist_calibration.outcomes_of(out)
            diff = xdist_calibration.compare(outcomes["serial"], outcomes["parallel"])
            enabled, reason = xdist_calibration.decide(
                timings["serial"], timings["parallel"], diff,
                min_speedup=_key(settings, "xdist_min_speedup", xdist_calibration.DEFAULT_MIN_SPEEDUP),
                min_serial_s=xdist_calibration.MIN_SERIAL_S)
            return _record(state_dir, repo, rec, head, tests, files, diff, reason, log,
                           enabled=enabled, n=n, serial_s=timings["serial"],
                           parallel_s=timings["parallel"])
        finally:
            seams.git(repo_root, "worktree", "remove", "--force", str(tree))
    finally:
        for p in (tree, *temps):
            shutil.rmtree(p, ignore_errors=True)


def calibrate(repo_root, state_dir, settings, *, seams=None, force=False,
              now=None, holder=None, log=print) -> dict:
    """Prove (or re-prove) ` -p xdist -n N` for one repo and write the record.
    Guards return the unchanged record with a reason, never an exception."""
    from agentflow_loop import verify
    repo_root = Path(repo_root).resolve()
    repo, rec = repo_root.name, xdist_calibration.load(state_dir, repo_root.name)
    held = functools.partial(_unchanged, rec, repo=repo, log=log)
    if (getattr(settings, "verify", None) or {}).get("calibrate_xdist", True) is False:
        return held("calibrate_xdist is false in [verify]")
    if not any((repo_root / f).exists() for f in ("pyproject.toml", "pytest.ini")):
        return _stuck(state_dir, repo, rec, "no pyproject.toml or pytest.ini", log, now)
    if rec and not rec.get("pending") and not force \
            and not xdist_calibration.stale(rec, None) \
            and not verify_xdist.outgrown(rec, repo_root):
        return held("record is fresh (re-calibrate with --force)")
    if not verify_xdist.has_xdist(repo_root):
        return _record(state_dir, repo, rec, "", 0, [], {}, verify_xdist.NOT_DECLARED, log,
                       recommendation=f"add pytest-xdist to {repo}'s dev "
                                      "dependency group through a normal PR")
    d = verify_workers.worker_decision(settings)
    if int(d.get("workers") or 1) < 2:
        return held(f"guards: {d.get('source') or 'workers=1'}")
    holder = str(holder or getattr(settings, "name", "") or "xdist-calibrate")
    seams = seams or verify.default_seams()
    dec = heavy_gate.admit(settings, kind="verify", holder=holder, log=log, now=now,
                           free_ram=getattr(seams, "free_ram", None),
                           pid_alive=getattr(seams, "pid_alive", None))
    if not dec.ok:
        return held(f"held: {dec.reason}")
    try:
        with heavy_test_slot.slot("xdist-calibrate", settings=settings,
                                  state_dir=state_dir, log=log):
            return _finish(repo_root, state_dir, settings, seams, d, rec, log, now)
    except heavy_test_slot.HeavySlotTimeout as exc:
        return held(f"held: {exc}")
    finally:
        heavy_gate.release(settings, dec.lease)


def _cooling(state_dir, repo, now) -> bool:
    """True while a stuck repo's `tried_at` is inside RETRY_COOLDOWN_S."""
    tried = (xdist_calibration.load(state_dir, repo) or {}).get("tried_at")
    return isinstance(tried, (int, float)) and now - tried < RETRY_COOLDOWN_S


def run_pending(workspace_root, state_dir, holder, settings, *, seams=None,
                log=print, now=None) -> dict | None:
    """One pending calibration for the lane's idle pass: the first repo by
    name whose record says pending, is not cooling down after a stuck try
    and whose checkout exists; None when nothing is pending. Fail-soft."""
    try:
        now = time.time() if now is None else float(now)
        names = sorted(
            p.name for p in (Path(state_dir) / "verify").iterdir()
            if p.is_dir() and xdist_calibration.pending(state_dir, p.name))
        for repo in names:
            if (Path(workspace_root) / repo).is_dir() \
                    and not _cooling(state_dir, repo, now):
                return calibrate(Path(workspace_root) / repo, state_dir,
                                 settings, seams=seams, holder=holder,
                                 now=now, log=log)
        return None
    except Exception as exc:                                             # noqa: BLE001
        log(f"xdist-calibrate: run_pending skipped: {exc}")
        return None
