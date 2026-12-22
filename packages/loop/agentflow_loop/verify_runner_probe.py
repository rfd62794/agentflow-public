"""The verify lane's pytest-runner guards: an xdist probe and usage-error triage.

The lane widens the default suite with `-n <workers>` (verify_suite) without
knowing whether the repo's dev dependency-group carries pytest-xdist. A repo
without it (RFDGameStudio: pytest + pytest-rerunfailures only) makes pytest
exit 4 - `error: unrecognized arguments: -n` - within seconds, and the lane
recorded `not_safe` for a diff that was never tested (RFDGameStudio #279
@00098271, 2026-10-12). Two guards, both pure of verify.py's state:

- adapt(): before the suite starts, ask the resolved verify environment
  `<uv run prefix> python -c "import xdist"`; ModuleNotFoundError for xdist
  drops `-n` (the suite runs serial, the evidence says why). The answer is
  cached per (env_hash, prefix). An unreadable answer (no uv, a timeout)
  keeps `-n` exactly as before - the probe only ever removes a flag it has
  proof is unsupported.
- run_error(): a pytest usage error (exit 4, or an `unrecognized arguments`
  tail) and "no tests collected" (exit 5) are the RUNNER failing, never a
  safety verdict on the diff. verify records them as a `verify-error` outcome
  (not `not_safe`); the lane retries it after RETRY_AFTER_S, merge defers on it.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

# `uv run [--extra <name>]... pytest ...`: the shape suite_decision builds (and a
# scoped tier suite shares). A repo's own check or a recipe is not this shape.
_PYTEST_RE = re.compile(r"^(?P<prefix>uv run(?: --extra \S+)*) pytest\b")
_N_RE = re.compile(r"(?:^|\s)-n\s+\d+")

#: How long a stored verify-error report holds the candidate before the lane runs it again.
RETRY_AFTER_S = 600
_PROBE_TIMEOUT_S = 300

_CACHE: dict[tuple[str, str], bool] = {}


def has_workers(suite) -> bool:
    """True when `suite` is a uv-run pytest command carrying an `-n N` flag."""
    s = str(suite or "")
    return bool(_PYTEST_RE.match(s) and _N_RE.search(s))


def xdist_importable(probe, suite, tree, env_hash: str = "", timeout: int = _PROBE_TIMEOUT_S):
    """True / False / None (could not tell) - is pytest-xdist importable in the
    environment `suite` would run in? `probe` is a (command, cwd, timeout) ->
    (code, out) callable; definitive answers are cached per (env_hash, prefix)."""
    m = _PYTEST_RE.match(str(suite or ""))
    if probe is None or m is None:
        return None
    prefix = m.group("prefix")
    key = (str(env_hash or ""), prefix)
    if env_hash and key in _CACHE:
        return _CACHE[key]
    try:
        code, out = probe(f'{prefix} python -c "import xdist"', tree,
                          min(int(timeout), _PROBE_TIMEOUT_S))
    except Exception:                                                    # noqa: BLE001
        return None
    if code == 0:
        answer = True
    elif "xdist" in (out or "") and "No module named" in (out or ""):
        answer = False
    else:
        return None
    if env_hash:
        _CACHE[key] = answer
    return answer


def adapt(suite, rep, tree, seams, timeout) -> str:
    """`suite`, with its `-n N` dropped when the verify environment has no
    pytest-xdist. Records the effective command and the reason on `rep`. No probe
    seam, no `-n`, or an unreadable probe answer returns `suite` unchanged."""
    if not has_workers(suite):
        return suite
    answer = xdist_importable(getattr(seams, "probe", None), suite, tree,
                              getattr(rep, "env_hash", ""), timeout)
    if answer is not False:
        return suite
    serial = _N_RE.sub("", suite, count=1)
    rep.suite_cmd = serial
    rep.workers_why = ((rep.workers_why + "; ") if rep.workers_why else "") + \
        "pytest-xdist is not installed in the verify environment: ran serial, -n dropped"
    return serial


def run_error(suite, code, out) -> str:
    """The runner-failure reason for a uv-run pytest suite that ended in a usage
    error or collected nothing, else "". Never a verdict on the diff."""
    if not _PYTEST_RE.match(str(suite or "")):
        return ""
    text = out or ""
    sig = next((ln.strip() for ln in text.splitlines()
                if "unrecognized arguments" in ln), "")
    if code == 4 or (sig and code in (2, 3, 127)):
        return (f"pytest usage error (exit {code}): {sig or 'see the log tail'} "
                "- the runner failed, the diff was not tested")
    if code == 5:
        return "no tests collected (pytest exit 5) - the diff was not tested"
    return ""


def retry_due(report, now=None) -> bool:
    """True for a stored `verify-error` report old enough that the lane should
    run the candidate again; every other report (and a young one) stands."""
    if not isinstance(report, dict) or report.get("outcome") != "verify-error":
        return False
    try:
        at = datetime.fromisoformat(str(report.get("checked_at") or ""))
    except ValueError:
        return True
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return ((now or datetime.now(timezone.utc)) - at).total_seconds() >= RETRY_AFTER_S
