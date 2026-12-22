"""Per-repo pytest-xdist calibration: the record file and the pure logic.

A manifest that MENTIONS pytest-xdist proves nothing about whether a repo's
suite gives the same answers under `-n` or whether parallel is even faster.
The measured answer lives in `<state_dir>/verify/<repo>/xdist-calibration.json`
- machine-written state beside the verify reports, never agentflow.toml and
never the repo itself. Record shape: {"enabled": bool, "reason": str,
"n": int, "tests": int, "serial_s": float, "parallel_s": float,
"sample_files": [str], "diff": [first 10 ids], "at": ISO UTC, "head": sha,
"pending": bool, "recommendation": str}; a bare pending one means "calibrate".
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path

FILE_NAME = "xdist-calibration.json"
RECAL_FRACTION = 0.20
DEFAULT_MAX_TESTS = 300
DEFAULT_MIN_SPEEDUP = 1.25
MIN_SERIAL_S = 20.0
MAX_SAMPLE_FILES = 200

# `pytest -rA` short-summary lines: `PASSED tests/t.py::test_x`; the skip form
# carries a `SKIPPED [1] path.py:12: reason` id token instead of a :: id.
_OUTCOME_RE = re.compile(r"^(PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)\s+(\S+)")
_SKIP_ID_RE = re.compile(r"\[\d+\]\s+(\S+)")
_COLLECTED_RE = re.compile(r"(\d+)\s+(?:tests?\s+)?collected")
#: Duplicate id -> keep the worst status, in this order (first is worst).
_WORST = ("ERROR", "FAILED", "SKIPPED", "XFAIL", "XPASS", "PASSED")


def path_for(state_dir, repo) -> Path:
    """<state_dir>/verify/<repo>/xdist-calibration.json."""
    return Path(state_dir) / "verify" / str(repo) / FILE_NAME


def load(state_dir, repo) -> dict | None:
    """The record, or None on a missing/corrupt/non-dict file. Never raises."""
    try:
        data = json.loads(path_for(state_dir, repo).read_text("utf-8"))
    except Exception:                                                    # noqa: BLE001
        return None
    return data if isinstance(data, dict) else None


def save(state_dir, repo, record) -> None:
    """Atomic write: mkstemp in the record's own dir + os.replace, exactly
    heavy_lease._write's pattern - a torn record never reaches a reader. The
    record is advisory state, so a write failure is swallowed, never raised."""
    try:
        path = path_for(state_dir, repo)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".xdist-cal-",
                                   suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(record, handle)
            os.replace(tmp, path)
        except Exception:
            os.unlink(tmp)
    except Exception:                                                    # noqa: BLE001
        pass


def outcomes_of(out: str) -> dict[str, str]:
    """{test id: status} from `pytest -rA` output; {} when nothing parses."""
    results: dict[str, str] = {}
    for raw in (out or "").splitlines():
        line = raw.strip()
        m = _OUTCOME_RE.match(line)
        if not m:
            continue
        status, ident = m.group(1), m.group(2)
        if status == "SKIPPED":
            # `SKIPPED [1] path.py:12: reason` - id is the path:line token
            # after the count, its trailing colon stripped.
            skip = _SKIP_ID_RE.search(line, m.end(1))
            if not skip:
                continue
            ident = skip.group(1).rstrip(":")
        prev = results.get(ident)
        if prev is None or _WORST.index(status) < _WORST.index(prev):
            results[ident] = status
    return results


def compare(serial: dict, parallel: dict) -> list[str]:
    """Sorted ids whose outcome differs or that exist on one side only; []
    only when both maps are non-empty and equal - an empty side can never
    pass for "identical" (it reported no per-test output)."""
    if not serial or not parallel:
        return ["<no per-test output>"]
    if serial == parallel:
        return []
    return sorted(k for k in set(serial) | set(parallel)
                  if serial.get(k) != parallel.get(k))


def decide(serial_s, parallel_s, diff, *, min_speedup, min_serial_s) \
        -> tuple[bool, str]:
    """(enabled, reason): parallel is earned only by identical outcomes AND a
    speedup of at least min_speedup on a suite serial enough to matter."""
    if diff:
        return False, f"outcomes differ on {len(diff)} test(s)"
    if serial_s < min_serial_s:
        return False, f"suite too fast to matter (serial {serial_s:.0f}s)"
    if parallel_s * min_speedup > serial_s:
        return False, (f"not faster: serial {serial_s:.0f}s, "
                       f"parallel {parallel_s:.0f}s")
    return True, f"identical outcomes, {serial_s / parallel_s:.1f}x faster"


def collect_of(out: str) -> tuple[int | None, list[str]]:
    """(total, ids) from `pytest --collect-only -q` output: the ids are the
    `::` lines, the total the LAST `N tests collected` / `N collected` line."""
    ids, total = [], None
    for line in (out or "").splitlines():
        s = line.strip()
        if "::" in s:
            ids.append(s)
        if m := _COLLECTED_RE.search(s):
            total = int(m.group(1))
    return total, ids


def sample_files(ids, max_tests) -> list[str]:
    """The calibration sample: whole test files in sorted order until the
    sample holds at least max_tests tests (or files run out); never more
    than MAX_SAMPLE_FILES file arguments."""
    counts: dict[str, int] = {}
    for tid in ids:
        f = str(tid).split("::", 1)[0]
        counts[f] = counts.get(f, 0) + 1
    files, n = [], 0
    for f in sorted(counts):
        if len(files) >= MAX_SAMPLE_FILES:
            break
        files.append(f)
        n += counts[f]
        if n >= max_tests:
            break
    return files


def stale(record, collected_total: int | None) -> bool:
    """Calibration is due: no record, a pending one, or a collected count that
    moved >RECAL_FRACTION from the record's `tests` - a None total is never
    stale by count (an unknown count cannot prove drift)."""
    if not isinstance(record, dict):
        return True
    if record.get("pending"):
        return True
    if collected_total is None:
        return False
    try:
        tests, total = (float(record.get("tests") or 0),
                        float(collected_total))
    except (TypeError, ValueError):
        return False
    return abs(total - tests) / max(tests, 1) > RECAL_FRACTION


def pending(state_dir, repo) -> bool:
    """True while the repo's record is the "calibrate me" marker."""
    rec = load(state_dir, repo)
    return bool(rec and rec.get("pending"))


def request_calibration(state_dir, repo) -> None:
    """Queue calibration for an unproven repo: {"pending": true} only when no
    record exists - a decided record is never overwritten. Never raises."""
    try:
        if load(state_dir, repo) is None:
            save(state_dir, repo, {"pending": True})
    except Exception:                                                    # noqa: BLE001
        pass


def note_run_total(state_dir, repo, total: int) -> None:
    """A suite just ran `total` tests: no record means calibrate me; a
    decided record whose count moved >20% goes back to pending. A `total`
    <= 0 says nothing and is ignored. Never raises."""
    try:
        if int(total or 0) <= 0:
            return
        rec = load(state_dir, repo)
        if rec is None:
            save(state_dir, repo, {"pending": True})
            return
        # A record with no measured count (e.g. "pytest-xdist not declared",
        # tests 0) has nothing to drift from; outgrown() re-queues it.
        if not rec.get("pending") and int(rec.get("tests") or 0) > 0 \
                and stale(rec, int(total)):
            rec["pending"] = True
            save(state_dir, repo, rec)
    except Exception:                                                    # noqa: BLE001
        pass
