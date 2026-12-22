"""Run a repo's own suite/coverage command and read the result.

The floor (docs/PRIORITIES.md, 2026-09-22) is 0 failing and 0 skipped tests, with
per-repo coverage targets measured weekly. The backlog policy authorises
`failing-test`, `skipped-test` and `coverage-below-target` work, but those kinds
can only be found by running the suite the install's `backlog_policy.yaml` names
for the repo - which is what this module does, and nothing else.

Three properties keep a suite-runner safe inside a finder that fires every tick:

  dirty check   a checkout with uncommitted changes is never measured - a
                half-edited tree is not the repo's state
  caching       results live in `<state_dir>/quality.json` per repo: the suite
                runs at most once a day, the coverage command at most every
                `measure_every_days`, so every other pass is a file read
  never raise   `run` reports a skipped measurement as None; `parse` reports an
                unreadable summary as all-None. The finders turn both into
                "nothing to report", never into a finding of their own.

A stale measurement is a whole suite run (up to DEFAULT_TIMEOUT_S each), so the
tick never takes one itself: it measures with `inline=False`, which reads the
cache and answers a stale entry as-is, and `spawn_worker` starts one detached
`agentflow backlog measure` that refreshes the stale entries behind the
machine-wide heavy-test slot. On 2026-12-03 the inline run held the tick silent
for 20+ minutes per pass (ProtectedApp alone timed out at 900 s while
the slot was saturated) until liveness ended it, and the tick never reached
propulsion.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import procs, repo_env

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def _gaming_flag() -> int:
    """0, or BELOW_NORMAL_PRIORITY_CLASS while this install's power mode is gaming.
    A settings load failure must never break a suite run that has nothing to do
    with power mode - any error is 0."""
    try:
        from agentflow_loop import config as loop_config, power as loop_power
        return loop_power.priority_flags(loop_config.load())
    except Exception:
        return 0


SUITE_MAX_AGE = timedelta(days=1)        # the suite runs at most once a day
DEFAULT_MEASURE_EVERY_DAYS = 7
DEFAULT_TIMEOUT_S = 900

# `N word` is the shape both summaries share: pytest's
# `12 passed, 1 failed, 2 skipped, 1 error in 3.2s` and vitest's
# `Tests  1639 passed | 35 skipped (1674)`.
_COUNT_RE = re.compile(r"(\d+)\s+(passed|failed|skipped|errors?)\b")


def parse(output: str) -> dict:
    """Suite counts out of a pytest or vitest summary.

    The last `N word` per counter wins - the summary is what comes last. A
    counter the output never mentions is None (not measured, not zero), and
    output with nothing recognisable is all-None.
    """
    counts = {"passed": None, "failed": None, "skipped": None, "errors": None}
    for number, word in _COUNT_RE.findall(output or ""):
        counts["errors" if word.startswith("error") else word] = int(number)
    return counts


def tail(text: str, lines: int) -> str:
    """The last `lines` lines of a suite output - the part a finding quotes."""
    return "\n".join((text or "").splitlines()[-lines:])


def run(root: Path, command: str, timeout: int, seams) -> tuple[int | str, str] | None:
    """Run the policy's command in the repo root; None when the checkout is dirty.

    A suite measures the repo's state; a half-edited tree is nobody's state, so
    a dirty (or unreadable) checkout is skipped rather than measured and cached
    as if it were true.
    """
    code, out = seams.git(root, "status", "--porcelain")
    if code != 0 or (out or "").strip():
        return None
    return seams.run(command, root, timeout)


def _fresh(entry: dict, now: datetime, max_age: timedelta) -> bool:
    try:
        at = datetime.fromisoformat(str(entry.get("at", "")))
    except ValueError:
        return False
    return now - at < max_age


def _load(state_dir: Path) -> dict:
    try:
        raw = json.loads((state_dir / "quality.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _atomic_write(path: Path, data: dict) -> None:
    """Write JSON through a temp file and os.replace, so a reader (the tick, the
    doctor) never sees a torn file while the detached worker is saving."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(data, indent=1))
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _save(state_dir: Path, data: dict) -> None:
    _atomic_write(state_dir / "quality.json", data)


#: A repo whose last measurement attempt was skipped (dirty or unreadable
#: checkout) is not re-attempted - and no worker is respawned for it - for this
#: long; without it every tick respawned a worker that skipped the same repo.
SKIPS_FILE = "quality-skips.json"
SKIP_BACKOFF = timedelta(hours=6)
SKIP_REASON = "dirty or unreadable checkout"


def _load_skips(state_dir: Path) -> dict:
    try:
        raw = json.loads((state_dir / SKIPS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def skip_recent(state_dir: Path | None, repo: str, kind: str, now: datetime,
                backoff: timedelta = SKIP_BACKOFF) -> str | None:
    """The reason of this (repo, kind)'s last skipped attempt when it is inside
    the backoff window, else None."""
    if state_dir is None:
        return None
    entry = _load_skips(state_dir).get(f"{repo}/{kind}")
    if isinstance(entry, dict) and _fresh(entry, now, backoff):
        return str(entry.get("reason") or SKIP_REASON)
    return None


def _skip_set(state_dir: Path, repo: str, kind: str, reason: str | None, now: datetime) -> None:
    data = _load_skips(state_dir)
    key = f"{repo}/{kind}"
    if reason is None:
        if key not in data:
            return
        del data[key]
    else:
        data[key] = {"at": now.isoformat(timespec="seconds"), "reason": reason}
    try:
        _atomic_write(state_dir / SKIPS_FILE, data)
    except OSError:
        pass                              # advisory: a lost note only costs a retry


def is_stale(repo: str, kind: str, command: str | None, max_age: timedelta,
             state_dir: Path | None, now: datetime) -> bool:
    """True when `measure` would have to run the command: a command is
    configured, there is a state dir to cache in, and the cache entry is
    missing or older than `max_age`. Reads only the cache file."""
    if not command or state_dir is None:
        return False
    entry = (_load(state_dir).get(repo) or {}).get(kind) or {}
    return not _fresh(entry, now, max_age)


def measure(root: Path, repo: str, kind: str, command: str | None, max_age: timedelta,
            state_dir: Path | None, seams, now: datetime,
            timeout: int = DEFAULT_TIMEOUT_S, inline: bool = True) -> dict | None:
    """The cached `{"at", "code", "output"}` for (repo, kind), refreshed when stale.

    None means no measurement: no command configured for the repo, no state dir
    to cache in, or a dirty checkout. It never means failure - the finders treat
    it as "nothing to report".

    `inline=False` is the tick's mode: a stale entry is answered as it stands
    (the last measurement, or None when there never was one) and the command is
    NOT run - the detached `backlog measure` worker refreshes it.
    """
    if not command or state_dir is None:
        return None
    data = _load(state_dir)
    entry = (data.get(repo) or {}).get(kind) or {}
    if _fresh(entry, now, max_age):
        return entry
    if not inline:
        return entry or None
    result = run(root, command, timeout, seams)
    if result is None:                    # a dirty checkout is not a measurement
        _skip_set(state_dir, repo, kind, SKIP_REASON, now)
        return None
    code, output = result
    entry = {"at": now.isoformat(timespec="seconds"), "code": code, "output": output}
    # Re-read right before the write: the worker may have saved another repo's
    # entry while this suite ran, and a stale copy would drop it.
    data = _load(state_dir)
    data.setdefault(repo, {})[kind] = entry
    _save(state_dir, data)
    _skip_set(state_dir, repo, kind, None, now)
    return entry


def format_status(status: dict) -> str | None:
    """"quality cache: 3 stale (oldest 26h), 1 never measured (R: reason)" for
    backlog.quality_status's dict; None when nothing is stale or unmeasured."""
    stale, never = status.get("stale") or [], status.get("never") or []
    if not stale and not never:
        return None
    parts = []
    if stale:
        parts.append(f"{len(stale)} stale (oldest {int(max(a for _r, _k, a in stale) / 3600)}h)")
    if never:
        why = "; ".join(f"{r}: {reason}" if reason else r for r, _k, reason in never[:5])
        parts.append(f"{len(never)} never measured ({why})")
    backed = status.get("backed_off") or []
    if backed:
        parts.append(f"{len(backed)} backed off")
    return "quality cache: " + ", ".join(parts)


def default_seams() -> SimpleNamespace:
    """The real subprocess seams. `run` is shell=True only because the command
    comes from the install's policy file, never from a model - the same contract
    precheck.default_seams runs under."""

    def git(repo_path: Path, *args: str) -> tuple[int, str]:
        result = subprocess.run(
            ["git", "-C", str(repo_path), *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW,
        )
        return result.returncode, (result.stdout or "") + (result.stderr or "")

    def run_command(command: str, cwd: Path, timeout: int) -> tuple[int | str, str]:
        return procs.run_killing_tree(command, cwd=cwd, timeout=timeout,
                                       env=repo_env.clean_env(cwd),
                                       creationflags=_gaming_flag())

    return SimpleNamespace(git=git, run=run_command)


#: The single-flight lock of the detached measurement worker (os_file_lock via
#: verify_lane._LaneLock): the OS frees it when the worker dies.
LOCK_NAME = "agentflow-quality-measure.lock"


def spawn_worker(settings, *, spawn_fn=None, probe=None, free_ram=None, log=None) -> bool:
    """Start `agentflow backlog measure` detached; the tick never waits on it.

    True when a worker was started; False when one already holds its lock, the
    free RAM is under the heavy floor (the same gate the verify lane's spawn
    uses) or the launch failed. Never raises: a worker that cannot start is a
    measurement that stays stale until the next tick tries again."""
    log = log or (lambda line: None)
    try:
        from agentflow_loop import heavy_gate
        from agentflow_loop.verify_lane import _LaneLock
        state_dir = settings.state_dir
        if probe is None:
            def probe() -> bool:
                lock = _LaneLock(state_dir, name=LOCK_NAME)
                if not lock.try_acquire():
                    return False
                lock.release()
                return True
        if not probe():
            return False                    # a measurement worker is running
        if not heavy_gate.ram_ok(settings, log=log, free_ram=free_ram):
            log("quality: measurement worker not spawned - under the heavy RAM floor")
            return False
        if spawn_fn is None:
            from agentflow_loop import levels
            spawn_fn = levels._spawn_tick
        spawn_fn(("backlog", "measure"))
        return True
    except Exception as exc:                                         # noqa: BLE001
        log(f"quality: measurement worker not spawned: {exc}")
        return False
