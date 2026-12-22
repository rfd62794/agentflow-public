"""The free-lane test-writer pilot's acceptance gate (Free_Lane_Test_Writer_Pilot).

The queued `Auto_untested-module-*` directives each ask for exactly one new
test file and no source edits - the lowest-risk build class there is, and
the pilot for whether a free lane can do real harness work. This module is
what "the gate passed" means for one such run's worktree:

a) the diff against the run's base adds exactly one new file, a .py file
   under a tests* directory (tests/, tests_loop/, tests_core/, ...);
b) nothing else differs - no source edit, no second addition, no delete,
   no rename, committed or not (the status sweep catches untracked work);
c) the new test file passes under the repo's own runner;
d) the mutation check holds (pilot_test_mutation.check): stub the module's
   first public function and at least one of the new tests must fail.

check(worktree, base, module) -> (passed, reason). `git` and `run_tests`
are injected callables - `git(cwd, *args) -> (rc, output)` and
`run_tests(cwd, test_path) -> (rc, output)` - so the gate never shells out
under test; the defaults (_git, pilot_test_mutation.default_run_tests) are
the live seams the pilot's controller step uses. `mutation` is injectable
for the same reason. Every failure path returns a reason string a report
can print verbatim; the gate fails closed on any lookup that errors.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from agentflow_loop import pilot_test_mutation

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

_STATUS_WORD = {"M": "modifies", "D": "deletes", "R": "renames",
                "C": "copies", "T": "retypes"}


def _git(cwd, *args) -> tuple[int, str]:
    """The live git seam: bytes captured,
    decoded utf-8/replace, 60s ceiling, no console window."""
    try:
        r = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True,
                           text=True, encoding="utf-8", errors="replace",
                           stdin=subprocess.DEVNULL, timeout=60,
                           creationflags=_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return -1, str(exc)
    return r.returncode, (r.stdout or "") + (r.stderr or "")


def is_test_path(path: str) -> bool:
    """True for a .py file with a tests* directory somewhere above it
    (tests/, tests_loop/, tests_core/ - the 'a tests* directory' the
    directive names)."""
    segs = str(path).replace("\\", "/").split("/")
    return segs[-1].endswith(".py") and \
        any(s.startswith("tests") for s in segs[:-1])


def _parse_name_status(out: str) -> list[tuple[str, str]]:
    """`git diff --name-status` lines -> [(status-letter, path)]. For a
    rename/copy the new path is the one recorded - either way a non-'A'
    line is a change the gate rejects."""
    changes = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) < 2 or not parts[0]:
            continue
        changes.append((parts[0][0], parts[-1].strip().strip('"')))
    return changes


def _parse_porcelain(out: str) -> list[tuple[str, str]]:
    """`git status --porcelain` lines -> [(status-letter, path)] with '??'
    and 'A ' both read as additions, so an uncommitted new test file is
    still a (valid) addition and uncommitted tracked edits still count."""
    changes = []
    for line in out.splitlines():
        if len(line) < 4:
            continue
        xy, path = line[:2], line[3:]
        path = path.rsplit(" -> ", 1)[-1].strip().strip('"')
        if not path:
            continue
        if xy == "??":
            changes.append(("A", path))
        else:
            letter = next((c for c in xy if c in "AMDRTC"), "M")
            changes.append((letter, path))
    return changes


def _changed_paths(git, worktree, base):
    """Every path differing from base, committed or not: the name-status
    diff (base vs worktree catches staged-but-uncommitted edits too) plus
    the porcelain sweep for untracked files. Returns (changes, error) -
    error non-None means the lookup itself failed, fail closed."""
    rc, out = git(worktree, "diff", "--name-status", base)
    if rc != 0:
        return None, f"git diff {base} failed (rc={rc}): {out.strip()[:200]}"
    changes: dict[str, str] = {}
    for status, path in _parse_name_status(out):
        changes.setdefault(path, status)
    rc, out = git(worktree, "status", "--porcelain")
    if rc != 0:
        return None, f"git status --porcelain failed (rc={rc})"
    for status, path in _parse_porcelain(out):
        changes.setdefault(path, status)
    return sorted((s, p) for p, s in changes.items()), None


def _tail(out: str) -> str:
    lines = [l.strip() for l in (out or "").splitlines() if l.strip()]
    return (lines[-1] if lines else "no output")[:200]


def check(worktree, base, module, *, git=None, run_tests=None,
          mutation=None) -> tuple[bool, str]:
    """(passed, reason). All four conditions must hold; the first failure's
    reason is returned so the pilot report can say exactly which gate the
    run hit."""
    git = git or _git
    run_tests = run_tests or pilot_test_mutation.default_run_tests
    mutation = mutation or pilot_test_mutation.check
    worktree = Path(worktree)

    changes, err = _changed_paths(git, worktree, base)
    if err is not None:
        return False, err
    others = [(s, p) for s, p in changes if s != "A"]
    if others:
        s, p = others[0]
        word = _STATUS_WORD.get(s, "touches")
        return (False, f"diff {word} {p} - only one added test file "
                       f"is allowed")
    adds = [p for s, p in changes if s == "A"]
    if not adds:
        return False, "no new test file added"
    if len(adds) > 1:
        return False, f"diff adds {len(adds)} new files - need exactly one"
    new_file = adds[0]
    if not is_test_path(new_file):
        return (False, f"new file {new_file} is not a .py file under a "
                       f"tests* directory")

    rc, out = run_tests(worktree, worktree / new_file)
    if rc != 0:
        return False, f"new tests fail (rc={rc}): {_tail(out)}"

    ok, reason = mutation(worktree, module, new_file, run_tests)
    if not ok:
        return False, f"mutation check failed: {reason}"
    return (True, f"ok: {new_file} added, tests pass, mutant killed")
