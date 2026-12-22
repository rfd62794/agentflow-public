"""Sha-keyed evidence records: a verify verdict as data, not a sentence.

docs/notes/2026-09-25-determinism-research.md, principle 2: verdicts are sha-keyed records
(`{branch, head, base, suite: {passed, failed, skipped}, lint, scope}`), not sentences in
mail or queue logs. The Merge_Sweep_Pulse incident is why: a prose "Done" on a branch whose
tip had moved recorded a fact about a commit that was no longer there. A record keyed by
(repo, head) answers only "is THIS exact commit verified" - a moved tip has no record, and
no record is the honest answer.

- One JSON file per verify run: `<state_dir>/evidence/<repo>__<head short sha>.json`,
  written atomically (tmp + replace) like the mailbox log. The full sha lives inside the
  record; the name's short form is for humans and for the `evidence_ref` mail token.
- A `kind="verdict"` mail's text carries `{"evidence_ref": "<repo>__<head>"}` rather than
  the record itself - the reference form keeps mail small, matching silver.py's
  MAX_COMMAND_CHARS discipline. `read_ref` resolves one back to the record.
- `read` never raises: no record, an unreadable file and a malformed one are all None -
  for a merge decision they are the same answer, "nothing usable".
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

SHORT = 12                                  # the head's form in file names and refs
_CLEAN_RE = re.compile(r"[^A-Za-z0-9._-]")    # repo/head are the filename - nothing else
_FIELDS = ("repo", "branch", "head", "base", "merged_tree", "suite", "lint",
           "scope", "at", "by")


@dataclass(frozen=True)
class Evidence:
    """What one verify run established about one exact commit; the key is (repo, head)."""
    repo: str                   # the repo's folder name, e.g. "AgentFlow"
    branch: str
    head: str                   # the commit this record is FOR - the key
    base: str                   # the base sha the head was merged onto for the check
    merged_tree: str            # `git merge-tree --write-tree base head`'s tree oid,
                                # "" when the merge is not clean
    suite: dict                 # {"passed": int, "failed": int, "skipped": int, "cmd": str},
                                # plus optional "seconds"/"workers" telemetry keys -
                                # additive, so pre-telemetry records (and records whose
                                # suite never ran) parse without them
    lint: dict | None           # {"passed": bool, "cmd": str}; None when no lint step ran
    scope: list[str]            # files the branch touched (`git diff --name-only base...head`)
    at: str                     # iso timestamp of the verify run
    by: str                     # the install/actor that ran it


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def short(head: str) -> str:
    return str(head).strip()[:SHORT]


def _clean(value) -> str:
    return _CLEAN_RE.sub("_", str(value))


def ref(repo: str, head: str) -> str:
    """The `evidence_ref` token: `<repo>__<head short sha>` - the record file's own stem."""
    return f"{_clean(repo)}__{short(head)}"


def dir_for(state_dir) -> Path:
    return Path(state_dir) / "evidence"


def path_for(state_dir, repo: str, head: str) -> Path:
    return dir_for(state_dir) / f"{ref(repo, head)}.json"


def default_state_dir() -> Path | None:
    """This install's configured state_dir, or None where no agentflow.toml resolves -
    verify runs from any clone and must not need one."""
    try:
        from agentflow_loop import config
        return Path(config.load().state_dir)
    except Exception:                                                    # noqa: BLE001
        return None


def default_by() -> str:
    """Who ran the verify: this install's name (its signing identity), else the dispatched
    agent's name, else ""."""
    try:
        from agentflow_loop import config
        name = config.load().name
        if name:
            return name
    except Exception:                                                    # noqa: BLE001
        pass
    return os.environ.get("AGENTFLOW_AGENT", "")


def write(state_dir, ev: Evidence) -> Path:
    """The record as <state_dir>/evidence/<ref>.json; tmp + replace so a reader never
    sees half a record."""
    path = path_for(state_dir, ev.repo, ev.head)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(asdict(ev), indent=1, sort_keys=True) + "\n",
                   encoding="utf-8")
    tmp.replace(path)
    return path


def same_head(inner, wanted) -> bool:
    """The record's own head is the head it is being used for: equal, or one is
    the other's prefix (a head_ref carries only SHORT chars). The file NAME keys
    a record; a renamed or hand-copied file must not vouch for another commit."""
    a, b = str(inner or "").strip().lower(), str(wanted or "").strip().lower()
    if not a or not b:
        return False
    if a == b:
        return True
    n = min(len(a), len(b))
    return n >= 7 and a[:n] == b[:n]


def read(repo: str, head: str, state_dir=None) -> Evidence | None:
    """The record for this exact (repo, head), or None. `state_dir` pins the directory;
    unset, this install's configured one is used (None when unconfigured -> None)."""
    sd = Path(state_dir) if state_dir else default_state_dir()
    if sd is None:
        return None
    try:
        data = json.loads(path_for(sd, repo, head).read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        if not same_head(data.get("head"), head):
            return None       # a record filed under this name for ANOTHER commit
        return Evidence(**{k: data[k] for k in _FIELDS})
    except (OSError, ValueError, TypeError, KeyError):
        return None


_EXIT_KEYS = ("exit", "exit_code", "suite_exit", "returncode")


def _whole(value):
    """`value` as an int, or None when it is missing, a bool or not a number -
    so a caller testing `== 0` fails closed on anything unreadable."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def suite_is_clean(suite, merged_tree, integrity=None) -> bool:
    """True only when a record's suite positively reads as a clean run on a
    clean merged tree: failed == 0 (missing or unreadable is NOT zero), no
    error count, no timeout, no runner error, no non-zero exit code, no
    skips (the 0-skipped floor verify applies to the suites it parses
    itself - a record carrying an explicit command's own exit code had its
    floor set by that command, verify.py's suite_exit gate), no integrity
    finding, and a truthy merged_tree. One reader for every consumer of a
    stored record, so a timed-out or errored run never passes as
    evidence."""
    if not isinstance(suite, dict) or not merged_tree:
        return False
    if _whole(suite.get("failed")) != 0:
        return False
    explicit_exit = any(suite.get(k) is not None for k in _EXIT_KEYS)
    for key in ("error", "skipped"):
        if key in suite and _whole(suite[key]) != 0 \
                and not (key == "skipped" and explicit_exit):
            return False
    if suite.get("timed_out") or suite.get("verify_error") \
            or suite.get("resource_kill"):
        return False
    for key in _EXIT_KEYS:
        if suite.get(key) is not None and _whole(suite[key]) != 0:
            return False
    # A suite that counted nothing is not evidence outside the docs tier:
    # lint_scope legitimately reports no pytest counts, but every other tier
    # ran tests - a crashed runner once recorded 0p/0f/0s with no exit code
    # and read clean (PokeAgent__91a6a1e9fa2c, 2026-11-15). Records without
    # run_tier predate the field and fail closed the same way.
    if suite.get("run_tier") not in ("docs", "skip", "scaffold") \
            and not (_whole(suite.get("passed")) or 0):
        return False
    return not (integrity or suite.get("integrity"))


def ref_text(ev: Evidence) -> str:
    """A verdict mail's `text`: the small JSON reference form, not the record itself."""
    return json.dumps({"evidence_ref": ref(ev.repo, ev.head)})


def read_ref(text: str, state_dir=None) -> Evidence | None:
    """The record a verdict mail body points at (`{"evidence_ref": "<repo>__<head>"}`),
    or None when the text is not a reference or names none."""
    try:
        value = json.loads(str(text)).get("evidence_ref")
    except (ValueError, AttributeError):
        return None
    if not isinstance(value, str) or "__" not in value:
        return None
    repo, _, head = value.rpartition("__")
    return read(repo, head, state_dir)


def record_verify(repo_root, rep, git, state_dir, tier: str = "full") -> str:
    """Write this run's Evidence record (<state_dir>/evidence/<repo>__<head>.json) and
    return its path; "" when there is no head to key on or no state_dir resolves. The
    record never changes the verdict: a verify that cannot leave a note is still a
    verify, so every failure here is swallowed. Moved out of verify.py in the fifth
    size-ratchet split (Verify_Head_Matches_PR_Directive)."""
    # Lazy: verify.py imports this module for Evidence/write at top level, so
    # reaching back for DEFAULT_SUITE and the deps recorder waits for call time.
    from agentflow_loop import verify, verify_deps, verify_failure_evidence
    if not rep.head or not rep.base_sha:
        return ""
    sd = Path(state_dir) if state_dir else default_state_dir()
    if sd is None:
        return ""
    try:
        # clean merge -> the merged tree oid; a conflict -> "" (no usable merged tree)
        merged = rep.merged_tree
        if not merged:
            code, out = git(repo_root, "merge-tree", "--write-tree", rep.base_sha, rep.head)
            merged = out.splitlines()[0].strip() if code == 0 and out.strip() else ""
        code, out = git(repo_root, "diff", "--name-only", f"{rep.base_sha}...{rep.head}")
        scope = sorted(out.split()) if code == 0 else []
        c = rep.counts
        ev = Evidence(
            repo=Path(repo_root).name, branch=rep.branch, head=rep.head,
            base=rep.base_sha, merged_tree=merged,
            # pytest "error" is a verdict-failing count too, so it folds into failed:
            # a consumer checking failed == 0 must not read an errored suite as clean
            # integrity findings (removed tests ...) ride the suite dict: the
            # merge gate reads them (suite_is_clean already fails on them) and
            # an integrity-only NOT SAFE must not read as a clean local run
            suite={"passed": int(c.get("passed", 0)),
                   "failed": int(c.get("failed", 0)) + int(c.get("error", 0)),
                   "skipped": int(c.get("skipped", 0)), "cmd": rep.suite_cmd,
                   "deps_mode": verify_deps.record_mode(repo_root, rep.suite_cmd,
                                                        verify.DEFAULT_SUITE),
                   # the evidence tier (this install verified locally) plus
                   # the explicit verifier identity - the merge gate reads
                   # both; run_tier keeps the exec tier the record used to
                   # carry in "tier"
                   "tier": "local-verify", "run_tier": tier,
                   "verifier": default_by(),
                   # the suite step's own exit code - the docs tier's
                   # lint_scope and a repo's own check set rep.suite_exit;
                   # dropping it here let a crashed run record 0p/0f/0s with
                   # no exit and read clean (PokeAgent__91a6a1e9fa2c)
                   **({"exit": rep.suite_exit}
                      if rep.suite_exit is not None else {}),
                   **verify_failure_evidence.evidence_fields(rep),
                   # integrity findings (removed tests ...) ride the suite dict
                   # when there are any: the merge gate reads them
                   # (suite_is_clean fails on them) so an integrity-only NOT SAFE
                   # never reads as a clean local run. Absent when clean, so
                   # clean records keep their shape.
                   **({"integrity": [str(f) for f in rep.integrity]}
                      if getattr(rep, "integrity", None) else {}),
                   # additive telemetry keys - records written before these
                   # existed (or whose suite never ran) simply lack them
                   **({"seconds": rep.suite_seconds, "workers": rep.suite_workers,
                       "priority": rep.suite_priority}
                      if rep.suite_seconds is not None else {}),
                   **({"cached_from": rep.cached["by"],
                      "cached_evidence": rep.cached.get("evidence_ref", "")}
                     if rep.cached else {}),
                   # what was reused instead of run (verify_reuse), for audit
                   **({"reused": rep.reuse["reason"]}
                      if getattr(rep, "reuse", None) else {})},
            lint=None,                             # verify runs no lint step today
            scope=scope, at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            by=default_by())
        return str(write(sd, ev))
    except Exception:                                                    # noqa: BLE001
        return ""
