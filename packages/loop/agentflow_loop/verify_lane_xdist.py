"""verify_lane's xdist-calibration hooks, split out to keep verify_lane small."""

from agentflow_loop import xdist_calibration, xdist_calibrate_run


def offer_pending(workspace_root, state_dir, holder, settings, seams, log) -> None:
    """Idle capacity: one pending xdist calibration; it owns its own heavy
    lease and slot. Never raises."""
    try:
        xdist_calibrate_run.run_pending(
            workspace_root, state_dir, holder, settings,
            seams=getattr(seams, "calibrate", None), log=log)
    except Exception:                                                    # noqa: BLE001
        pass


def _whole_suite_total(rep, tier) -> int | None:
    """The run's test count when it measured the whole default suite, else
    None. Only a green, fresh, single-command full-tier run qualifies: a
    targeted/docs slice, a red or erroring run (an import error reads as
    "1 error"), a timed-out or governor-killed partial run, a cache hit and a
    multi-step recipe (summed counts) would all read as drift and re-queue a
    heavy calibration for nothing."""
    counts = getattr(rep, "counts", None) or {}
    if (tier != "full" or getattr(rep, "suite_exit", 0) not in (0, None)
            or int(counts.get("failed") or 0) or int(counts.get("error") or 0)
            or getattr(rep, "timed_out", False)
            or getattr(rep, "resource_kill", False)
            or getattr(rep, "verify_error", "")
            or getattr(rep, "cached", None)
            or str(getattr(rep, "suite_cmd", "") or "").startswith("recipe:")):
        return None
    return sum(int(counts.get(k) or 0) for k in ("passed", "skipped"))


def note_total(state_dir, repo, rep, tier) -> None:
    """Xdist drift check: a >20% count move re-pends the repo's calibration
    record; a new repo queues one. Only a whole-suite run counts
    (_whole_suite_total). Never raises."""
    total = _whole_suite_total(rep, tier)
    if total is None:
        return
    try:
        xdist_calibration.note_run_total(state_dir, repo, total)
    except Exception:                                                    # noqa: BLE001
        pass
