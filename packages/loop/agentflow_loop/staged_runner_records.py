"""Record hygiene for staged runs: secret redaction and the slow-test ledger.

Split from staged_runner.py to keep both modules under the 600-line
architecture cap. staged_runner owns the unit plan/run loop and the
units.csv/jsonl schema; this module owns what is scrubbed before rows are
written and the in-repo slow-test ledger append. It is the lower module -
staged_runner imports it, never the reverse (Unit/UnitOutcome appear only in
type annotations, resolved under TYPE_CHECKING).
"""

from __future__ import annotations

import csv
import os
import re
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agentflow_loop.staged_runner import Unit, UnitOutcome

LEDGER_FIELDS = ["test_or_file", "kind", "secs", "file", "first_seen_utc", "sha"]
SLOW_TEST_S = 5.0
SLOW_FILE_S = 30.0
DURATION_RE = re.compile(r"^(\d+(?:\.\d+)?)s\s+(?:call|setup|teardown)\s+(.+?)\s*$")


def slow_durations(output: str, threshold: float = SLOW_TEST_S) -> dict[str, float]:
    """Per-test seconds summed across pytest's setup/call/teardown duration rows."""
    found: dict[str, float] = {}
    for raw in (output or "").splitlines():
        match = DURATION_RE.match(raw.strip())
        if not match:
            continue
        secs, nodeid = float(match.group(1)), match.group(2).strip()
        found[nodeid] = found.get(nodeid, 0.0) + secs
    return {nodeid: secs for nodeid, secs in found.items() if secs > threshold}


def _append_csv_rows(path: Path, fields: list[str], rows: list[dict]) -> None:
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    needs_header = not path.exists() or path.stat().st_size == 0
    with path.open("a", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, lineterminator="\n")
        if needs_header:
            writer.writeheader()
        writer.writerows(rows)


def _ledger_ignored(repo: Path, runner) -> bool:
    """True when docs/state/slow-tests.csv is gitignored, so ledger rows can't commit."""
    try:
        code, _out = runner(["git", "-C", str(repo), "check-ignore", "-q",
                             "docs/state/slow-tests.csv"],
                            cwd=repo, shell=False, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return False
    return code == 0


def append_slow_ledger(repo: Path, unit: Unit, outcome: UnitOutcome, sha: str,
                       *, enabled: bool = True, now=None) -> int:
    """Append this unit's slow rows to docs/state/slow-tests.csv; returns the count."""
    if not enabled or unit.kind != "pytest-file":
        return 0
    # Local import: this module is the lower layer, staged_runner the upper.
    from agentflow_loop import staged_runner as _runner
    stamp = _runner._iso((now or _runner.utcnow)())
    rows = []
    for nodeid, secs in slow_durations(outcome.output).items():
        flat = " ".join(nodeid.split())  # parametrized ids can embed newlines; rows stay one line
        rows.append({"test_or_file": flat, "kind": "test", "secs": round(secs, 2),
                     "file": unit.id, "first_seen_utc": stamp, "sha": sha})
    if outcome.secs > SLOW_FILE_S:
        rows.append({"test_or_file": unit.id, "kind": "file", "secs": round(outcome.secs, 2),
                     "file": unit.id, "first_seen_utc": stamp, "sha": sha})
    _append_csv_rows(repo / "docs" / "state" / "slow-tests.csv", LEDGER_FIELDS, rows)
    return len(rows)


_SECRET_NAME_RE = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL", re.IGNORECASE)
_SECRET_MIN_LEN = 8


def _env_secret_values() -> frozenset:
    """Values of secret-looking env vars, so records never persist them verbatim.

    A `command` unit stores its command line as the unit id and pytest failures
    can echo flags or env into the summary; both land in units.csv/jsonl. Any
    env value whose NAME looks secret and is long enough to be real is scrubbed
    from recorded text before it is written.
    """
    return frozenset(
        value for name, value in os.environ.items()
        if _SECRET_NAME_RE.search(name) and value and len(value) >= _SECRET_MIN_LEN)


def _redact(text, secrets: frozenset) -> str:
    clean = str(text)
    for secret in secrets:
        if secret in clean:
            clean = clean.replace(secret, "***")
    return clean
