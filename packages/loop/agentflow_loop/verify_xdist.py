"""pytest-xdist detection for the verify suite's `-n` widening.

The default suite can only carry `-n N` when the target repo declares
pytest-xdist itself: on a host with PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 an
installed-but-unregistered plugin is invisible, so `-n` makes pytest exit 4.
The probe is the queue package's static manifest read (xdist_probe), imported
lazily and fail-soft like verify_basetemp - an import or read failure means
False, and the suite stays serial rather than dying. `-p xdist` rides the flag
explicitly: with autoload off it registers the plugin, with autoload on it
resolves the already-registered name and no-ops.
"""

from __future__ import annotations

from pathlib import Path

#: The calibration record's reason when a repo did not declare pytest-xdist.
NOT_DECLARED = "pytest-xdist not declared"


def has_xdist(repo_root) -> bool:
    """True when a manifest under `repo_root` mentions pytest-xdist; False on
    a missing path, a manifest that does not, or any probe failure."""
    try:
        from directive_queue_mcp import xdist_probe
        return bool(xdist_probe.repo_has_xdist(Path(repo_root)))
    except Exception:                                                    # noqa: BLE001
        return False


def outgrown(rec, repo_root) -> bool:
    """A NOT_DECLARED record whose repo now declares pytest-xdist is stale:
    the PR the xdist-absent finding asked for landed, so the repo must be
    re-proved instead of staying serial forever on the old answer."""
    return (isinstance(rec, dict) and rec.get("reason") == NOT_DECLARED
            and has_xdist(repo_root))


def _calibration(repo_root) -> dict | None:
    """The repo's saved xdist-calibration record, or None; fail-soft - a
    broken settings/read path must never decide parallel policy."""
    try:
        from agentflow_loop import verify, xdist_calibration
        settings = verify._load_settings()
        state_dir = getattr(settings, "state_dir", None)
        return xdist_calibration.load(state_dir, Path(repo_root).name) \
            if state_dir else None
    except Exception:                                                    # noqa: BLE001
        return None


def _request_pending(repo_root, *, replace=False) -> None:
    """No record yet (or, with replace, an outgrown one): drop the
    {"pending": true} marker the verify lane's idle pass picks up. Behavior
    stays exactly as before. Never raises."""
    try:
        from agentflow_loop import verify, xdist_calibration
        settings = verify._load_settings()
        state_dir = getattr(settings, "state_dir", None)
        if state_dir and replace:
            xdist_calibration.save(state_dir, Path(repo_root).name,
                                   {"pending": True})
        elif state_dir:
            xdist_calibration.request_calibration(
                state_dir, Path(repo_root).name)
    except Exception:                                                    # noqa: BLE001
        pass


def parallel_flags(repo_root, workers: int) -> tuple[str, str]:
    """(flags, why) for the default suite: ` -p xdist -n N` when N > 1 and the
    repo declares xdist; ("", "") at N <= 1; ("", reason) when parallel was
    decided but the repo cannot honour it - the serial fallback is named, not
    silent. A saved calibration record may narrow the flag to its own n or
    refuse it outright - parallel is earned per repo, not assumed."""
    n = int(workers)
    if n <= 1:
        return "", ""
    if not has_xdist(repo_root):
        return "", (f"serial: pytest-xdist not declared in "
                    f"{Path(repo_root).name}'s manifests")
    rec = _calibration(repo_root)
    if rec is None or rec.get("reason") == NOT_DECLARED:
        # No proof yet, or the "not declared" answer is outgrown (has_xdist
        # just passed): queue a calibration and run as an unproven repo.
        _request_pending(repo_root, replace=rec is not None)
        return f" -p xdist -n {n}", ""
    if "enabled" not in rec:
        # A bare {"pending": true} marker is a request, not a decision - the
        # flags stay exactly what they were until a run proves otherwise.
        return f" -p xdist -n {n}", ""
    if not rec["enabled"]:
        reason = rec.get("reason") or "no reason"
        return "", f"serial: xdist calibration off ({reason})"
    n = min(n, int(rec.get("n") or 0))
    if n < 2:
        return "", f"serial: xdist calibration n={n} too small"
    return f" -p xdist -n {n}", ""


def serial_recipe_hint(repo_root, commands) -> str:
    """The workers-line note for a recipe whose test commands run pytest but
    never spell `-n` or `{workers}`: serial by design, now visible. "" when no
    command runs pytest, when one already carries the flag or placeholder, or
    when the repo declares no xdist (parallel was never on the table)."""
    commands = [str(c) for c in commands or []]
    if not any("pytest" in c for c in commands):
        return ""
    if any("-n " in c or "{workers}" in c or "{shards}" in c for c in commands):
        return ""
    if not has_xdist(repo_root):
        return ""
    return "serial recipe: no -n {workers} in the test command"
