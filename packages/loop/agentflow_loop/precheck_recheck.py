"""Merged-tree re-check and the pass-verdict evidence writer for precheck.

A red check on the branch's own worktree is not yet proof the branch broke
anything: the worktree sits on whatever base it was dispatched from, so reds
the stale base carries - or that the base still carries today - get billed to
the branch. On 2026-09-30 Beat_Read_Allowlist bounced Review -> Blocked twice
on 17 test_verify.py fails while its head was verified green upstream; the
same suite ran 39/39 green once origin/main was merged in (776c062f). A
failure may only bounce a row once it still shows on <base>+head merged and
not on the bare base - the same merged-tree-plus-control judgment verify()
makes for the merge-ready lane (249fff38), in a scratch worktree the same
janitor sweep already knows (agentflow-verify-*).

_precheck keeps the verdict flow; this module owns the subprocess-heavy parts
(the merged-tree control run, the Evidence record) plus the count/tail helpers
both halves share.
"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from agentflow_loop import heavy_test_slot, verify

_PASSED_RE = re.compile(r"(\d+) passed")
_FAILED_RE = re.compile(r"(\d+) failed")
_SKIPPED_RE = re.compile(r"(\d+) skipped")


def _tail(text: str, lines: int = 5) -> str:
    non_empty = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return " | ".join(non_empty[-lines:])


def _last_count(pattern: re.Pattern, text: str) -> int | None:
    found = pattern.findall(text or "")
    return int(found[-1]) if found else None


_MERGE_IDENT = ("-c", "user.name=agentflow-verify",
                "-c", "user.email=verify@agentflow.invalid")


def _resolve_sha(seams, repo_path: Path, *refs: str) -> str:
    """The first ref that resolves ('' when none do). `origin/<base>` is tried
    before the bare name: a checkout's local `main` can be as stale as the
    branch under review, and the remote-tracking ref is what a merge would
    actually meet."""
    for ref in refs:
        code, out = seams.git(repo_path, "rev-parse", "--verify", "-q", ref)
        if code == 0 and out.strip():
            return out.splitlines()[0].strip()
    return ""


def _write_evidence(trigger: dict, repo_path: Path, base: str, head: str,
                    changed_files, check_out: str, command: str,
                    settings, seams) -> str:
    """The pass verdict's Evidence record (evidence.write, the same shape
    verify._record leaves). `scope` is what the branch ACTUALLY touched - the
    diff's file set, not the declared globs - and `suite` the check command's
    own passed/failed/skipped counts. `changed_files` is the memoised diff so
    no second git call ever runs for it. Returns the record's path, or ""
    whenever it could not be written: bookkeeping never changes a verdict."""
    state_dir = getattr(settings, "state_dir", None)
    if not state_dir:
        return ""
    from agentflow_loop import evidence
    try:
        code, out = seams.git(repo_path, "rev-parse", base)
        base_sha = out.splitlines()[0].strip() if code == 0 and out.strip() else base
        files = changed_files() or set()
        code, out = seams.git(repo_path, "merge-tree", "--write-tree", base_sha, head)
        merged = out.splitlines()[0].strip() if code == 0 and out.strip() else ""
        ev = evidence.Evidence(
            repo=str(trigger.get("repo") or repo_path.name),
            branch=str(trigger.get("branch") or ""), head=str(head), base=str(base_sha),
            merged_tree=merged,
            suite={"passed": _last_count(_PASSED_RE, check_out) or 0,
                   "failed": _last_count(_FAILED_RE, check_out) or 0,
                   "skipped": _last_count(_SKIPPED_RE, check_out) or 0,
                   "cmd": command or ""},
            lint=None,                              # the gate runs no lint step today
            scope=sorted(files),
            at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            by=evidence.default_by())
        return str(evidence.write(state_dir, ev))
    except Exception:                                                     # noqa: BLE001
        return ""


def _merged_recheck(seams, repo_path: Path, base: str, head: str,
                    command: str, timeout: int) -> tuple[str, str, str] | None:
    """Re-run `command` on <base> with `head` merged in; on a merged red, a bare-
    base control run in the same tree tells inherited defects from new ones.

    Returns (kind, reason, merged_out):
      "clear"   - the merged run is clean; merged_out becomes the check's output
      "block"   - a defect the base does not also show reproduces on the merge
      "unknown" - red on the merge but every defect is also red on the base, or
                  the runs cannot be classified
    None when no merged tree could be built - the caller keeps its first answer.
    """
    base_sha = _resolve_sha(seams, repo_path, f"origin/{base}", base)
    if not base_sha:
        return None
    # Next to the repo, never under TMPDIR - a git subprocess must not cross the
    # dispatched env's basetemp/TMPDIR boundary (same rule as verify.py).
    tree = Path(tempfile.mkdtemp(prefix="agentflow-verify-",
                                 dir=Path(repo_path).resolve().parent))
    marker = tree.with_name(tree.name + ".janitor.json")
    verify._write_marker(marker, pid=os.getpid(),
                         started=datetime.now(timezone.utc))
    try:
        code, out = seams.git(repo_path, "worktree", "add", "--detach", "-f",
                              str(tree), base_sha)
        if code != 0:
            return None
        try:
            code, _ = seams.git(tree, *_MERGE_IDENT, "merge", "--no-ff",
                                "--no-edit", head)
            if code != 0:
                _, out = seams.git(tree, "diff", "--name-only",
                                   "--diff-filter=U")
                conflicted = [f for f in out.split() if f]
                conflicts = [f for f in conflicted
                             if f not in verify._BASE_SIDE_FILES]
                if conflicts or not conflicted:
                    seams.git(tree, "merge", "--abort")
                    if conflicts:
                        # A branch that cannot merge cleanly is honestly not
                        # reviewable; the conflict names what to resync.
                        return ("block",
                                "merge conflicts: " + ", ".join(conflicts), "")
                    return None          # a merge error, not a conflict list
                for f in conflicted:                     # base-side files only
                    seams.git(tree, "checkout", "--ours", "--", f)
                    seams.git(tree, "add", "--", f)
                seams.git(tree, *_MERGE_IDENT, "commit", "-q", "--no-edit")
            prepare = getattr(seams, "prepare", None)
            if prepare is not None:
                prepare(repo_path, tree)
            # One full suite at a time per machine: only the check run itself
            # is held - the clone, the worktree add and the merge above are not.
            with heavy_test_slot.slot(
                    f"pre-check re-run {Path(repo_path).name} {head}"):
                mcode, mout = seams.run(command, tree, timeout)
            if mcode == "timeout":
                # Same rule as the first run: a timeout proves nothing.
                return ("unknown",
                        "pre-check re-run on the merged tree timed out; "
                        "not a failure", mout)
            merged_failures = set(verify.failures_of(mout))
            merged_skips = _last_count(_SKIPPED_RE, mout) or 0
            if mcode == 0 and not merged_failures and not merged_skips:
                return ("clear", "", mout)
            # The control: same command, same prepared tree, bare base.
            seams.git(tree, "checkout", "-q", "--detach", base_sha)
            with heavy_test_slot.slot(
                    f"pre-check control run {Path(repo_path).name} {base}"):
                bcode, bout = seams.run(command, tree, timeout)
            base_failures = set(verify.failures_of(bout)) \
                if bcode != "timeout" else set()
            base_skips = (_last_count(_SKIPPED_RE, bout) or 0) \
                if bcode != "timeout" else 0
            new_failures = sorted(merged_failures - base_failures)
            if new_failures:
                extra = f" (+{len(new_failures) - 1} more)" \
                    if len(new_failures) > 1 else ""
                return ("block",
                        f"check failed ({mcode}) merged onto {base}; "
                        f"new vs {base}: {new_failures[0]}{extra}", mout)
            new_skips = merged_skips - base_skips
            if new_skips > 0:
                return ("block",
                        f"check shows {new_skips} skipped merged onto {base} "
                        "- the floor is 0 skipped", mout)
            if mcode != 0 and not merged_failures:
                if bcode == 0 or bcode == "timeout":
                    # Exit nonzero with nothing parseable and a clean or
                    # unanswering base: a defect the merge introduced that
                    # cannot be named - still the branch's, and the control
                    # could not exonerate it.
                    return ("block",
                            f"check failed ({mcode}) merged onto {base}: "
                            f"{_tail(mout)}", mout)
                return ("unknown",
                        f"check fails merged onto {base} and on {base} "
                        "itself; not proven this branch's", mout)
            return ("unknown",
                    f"check still fails merged onto {base}, but every defect "
                    f"is also red on {base} - not this branch's", mout)
        finally:
            cleanup = getattr(seams, "cleanup", None)
            if cleanup is not None:
                cleanup(tree)
            seams.git(repo_path, "worktree", "remove", "--force", str(tree))
            seams.git(repo_path, "worktree", "prune")
    finally:
        verify._remove_marker(marker)
        shutil.rmtree(tree, ignore_errors=True)
