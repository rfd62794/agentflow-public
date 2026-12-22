"""Architecture guard: a pid read off a run record is never probed bare.

Windows recycles pids, so `pid_alive(record.get("pid"))` reads a dead run as
alive whenever the number now belongs to an unrelated process - the
ghost-5252 class the run_alive seam exists to close. This walks every source
file under `agentflow_loop` and fails on a call named `pid_alive` that takes
one positional argument extracting `pid` from a run record (`run.get("pid")`,
`rec.get("pid")`, `record.get("pid")` and the `int(...)` wrappers around
them) with no `proc_started` alongside. The fix is `run_alive(record, ...)`
or the two-argument `(pid, proc_started)` call.

Deliberately NOT flagged: checks on pids that are not run-record pids - lock
files, pidfiles, process-table scans and the deliberate-kill sweep judge a
pid they already know belongs to the thing they watch.
"""

import ast
from pathlib import Path

LOOP = Path(__file__).resolve().parents[1] / "agentflow_loop"
_RECORD_NAMES = {"run", "rec", "record", "run_record"}


def _is_record_get(node) -> bool:
    """A `<record>.get("pid", ...)` call where <record> is named like a run record."""
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
        and node.func.attr == "get" and node.args \
        and isinstance(node.args[0], ast.Constant) and node.args[0].value == "pid" \
        and isinstance(node.func.value, ast.Name) \
        and node.func.value.id in _RECORD_NAMES


def _extracts_record_pid(arg) -> bool:
    return any(_is_record_get(node) for node in ast.walk(arg))


def _call_name(func) -> str | None:
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return None


def test_no_bare_pid_alive_on_a_run_record():
    bad = []
    for path in sorted(LOOP.rglob("*.py")):
        if path.name == "run_alive.py":
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call) or _call_name(node.func) != "pid_alive":
                continue
            if len(node.args) != 1 or any(k.arg == "proc_started" for k in node.keywords):
                continue
            if _extracts_record_pid(node.args[0]):
                bad.append(f"{path.name}:{node.lineno}")
    assert bad == [], "a run record's pid is never probed bare - " + ", ".join(bad)
