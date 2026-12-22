"""The verify lane's suite --basetemp pin: path-nest guard, sibling basetemp, and
the seam wrapper that carries `--basetemp=<dir>` into the suite's child env.

Split out of verify.py when it passed the 600-line architecture ratchet (2026-10).
verify.py re-imports these names, so `verify._suite_basetemp` etc. still resolve in
verify's namespace and monkeypatching them there still takes effect. `_run` and
SETUP_ENV_OVERRIDES are arguments to `_basetemp_seams` (verify passes its own
bindings at call time) so this module never imports verify.
"""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop.verify_recipe import Recipe

_N_FLAG = re.compile(r"(?:^|\s)-n\s+(\d+)")

# Bound at import, not per call: tests pin this to prove the thread-method
# branch (patching os.name itself would break pathlib's Path factory).
_ON_WINDOWS = os.name == "nt"


def _suite_timeout_addopts(tree) -> str:
    """The pytest-timeout flags item 8 adds to the suite's PYTEST_ADDOPTS:
    [verify] test_timeout_s (default 300; 0 disables) rendered as
    `--timeout=<s>` - plus `--timeout-method=thread` on Windows, pytest-
    timeout's own recommendation there - but ONLY when the merged tree's own
    environment declares pytest-timeout, the same gate the dispatch seam
    applies (an uninjected flag would be pytest's 'unrecognized arguments'
    exit 4). A repo without the plugin, a disabled timeout or a failed probe
    adds nothing - the suite runs exactly as before."""
    try:
        timeout_s = 300
        try:
            from agentflow_loop import config as loop_config
            settings = loop_config.load()
            timeout_s = max(0, int((getattr(settings, "verify", None) or {})
                                   .get("test_timeout_s", 300)))
        except Exception:                                                # noqa: BLE001
            timeout_s = 300
        if timeout_s <= 0:
            return ""
        try:
            from directive_queue_mcp import xdist_probe
            if not xdist_probe.repo_has_timeout(tree):
                return ""
        except Exception:                                                # noqa: BLE001
            return ""
        flags = f" --timeout={timeout_s}"
        if _ON_WINDOWS:
            flags += " --timeout-method=thread"
        return flags
    except Exception:                                                    # noqa: BLE001
        return ""


def _suite_sample(command: str) -> dict:
    """The sample spec _run hands its resource Sampler for one suite command
    (Agent_Resource_Tracking item 2b): the verify-suite kind plus the -n the
    command runs with (peak_worker_mb means per-worker cost; a serial run
    carries none)."""
    m = _N_FLAG.search(command or "")
    return {"kind": "verify-suite",
            "workers": int(m.group(1)) if m else None}


def _paths_nest(a: Path, b: Path) -> bool:
    """True when two paths are the same or one contains the other."""
    a, b = a.resolve(), b.resolve()
    return a == b or b in a.parents or a in b.parents


def _suite_basetemp(tree: Path) -> Path:
    """A sibling of the verify worktree (never inside it) that the suite's pytest
    uses as --basetemp, so a machine whose TEMP sits under the checkout cannot
    drop the run's tmp_path into the tree and trip config's state_dir guard."""
    return Path(tempfile.mkdtemp(prefix="agentflow-verify-tmp-", dir=str(tree.parent)))


def _basetemp_seams(seams, basetemp: Path, recipe: Recipe | None, _run,
                    SETUP_ENV_OVERRIDES, extra_addopts: str = "",
                    priority: str = "normal",
                    extra_env: dict | None = None,
                    governor=None, adaptive=None) -> SimpleNamespace:
    """`seams` with a `run` whose child env carries `--basetemp=<basetemp>` via
    PYTEST_ADDOPTS, appended to the session's own value (never overwriting it),
    plus any `extra_addopts` (item 8's --timeout flags - an empty string leaves
    the value byte-for-byte what it was). `priority` is the resolved [verify]
    priority, forwarded to `_run` so every launch through this seam - the
    default suite, a flat check, each recipe step and the baseline re-run -
    gets the same process class. `governor` is the suite governor's resolved
    spec (verify_gov.resolve; None or enabled=false leaves the run
    byte-identical), forwarded the same way: governed on suite work, never on
    setup steps. `extra_env` (verify_clone_env's clone settings
    seed - AGENTFLOW_CONFIG at a generated toml outside the worktree) is merged
    under the pin on every non-setup launch; its own PYTEST_ADDOPTS, if any, is
    dropped - the sibling pin and the session addopts win. The pin only reaches
    a run that IS verify's `_run` (passed in) - the one callable that can take
    an env - the same seam-identity rule _setup_env_seams uses. `adaptive` is
    the `[verify.adaptive]` config dict the seam forwards to `_run`, so the
    watched runner (and any cold-start seed the caller chose) applies to every
    launch through this seam. For a recipe
    the setup-stage override is folded in here rather than by stacking
    _setup_env_seams, which only wraps a bare `_run`."""
    if seams.run is not _run:
        return seams
    env_extra = dict(extra_env or {})
    env_extra.pop("PYTEST_ADDOPTS", None)
    addopts = " ".join(x for x in (os.environ.get("PYTEST_ADDOPTS", "").strip(),
                                   f"--basetemp={basetemp.as_posix()}",
                                   extra_addopts.strip()) if x)
    setup = set(recipe.setup) if recipe is not None else ()

    def run(command, cwd, timeout):
        # A recipe's setup steps keep _setup_env_seams' override untouched;
        # build and test steps carry the basetemp pin, and each gets a resource
        # sample (setup steps are not suite work - they stay unmeasured).
        extra = dict(SETUP_ENV_OVERRIDES) if command in setup \
            else {**env_extra, "PYTEST_ADDOPTS": addopts}
        sample = None if command in setup else _suite_sample(command)
        # Setup steps are not suite work: unmeasured, and also ungoverned -
        # the governor bounds suite runs, not the worktree's own env build.
        # The kwarg only goes out when a spec resolved: a dark governor is
        # literally today's call shape (seams faking _run need no new param).
        gov_kw = {} if governor is None or command in setup \
            else {"governor": governor}
        adaptive_kw = {} if adaptive is None else {"adaptive": adaptive}
        return _run(command, cwd, timeout, extra_env=extra, sample=sample,
                    priority=priority, **gov_kw, **adaptive_kw)

    return SimpleNamespace(**{**vars(seams), "run": run})
