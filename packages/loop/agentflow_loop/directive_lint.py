"""The directive linter: deterministic checks on a directive's own text and queue block.

`service.approve()` already gates who may run a directive and what it depends on,
but until now nothing read the text itself — a `| Status | Draft (Robert reviews
before approval) |` row parses to a non-Status literal and silently breaks queue
writes (2026-09-25). The checks below catch that class of mistake at authoring
time: `agentflow lint`, the doctor line, the brief line, the daily report and the
approve() gate all read this one registry.

`Finding`/`LintResult` copy agentflow_agents.specs' shape (same field names) so
both linters render identically — a deliberate copy, never an import: capability
manifests and directives are different domains and must not be coupled.

Errors gate approve(); warnings only surface. Every seam the checks need is
injectable so tests never touch a live queue (same convention as
gates.default_seams).

A future linter pass should treat `## What NOT to do` and any "Required from
user" section the same named-field way — linted fields, not prose (Devin
Playbooks' Forbidden Actions / Required-from-User precedent, portability note
docs/notes/2026-09-25-harness-portability-research.md item 3). That belongs to
Directive_Templates_Directive.md, not this module.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Callable, Literal

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


@dataclass(frozen=True)
class Finding:
    path: Path
    line: int | None
    code: str                 # stable, e.g. "queue-status", "dep-cycle"
    message: str
    level: Literal["error", "warning"] = "error"

    def __str__(self) -> str:
        where = f"{self.path}:{self.line}" if self.line else str(self.path)
        return f"{where}: {self.level}: [{self.code}] {self.message}"


@dataclass(frozen=True)
class LintResult:
    path: Path
    findings: list[Finding]

    @property
    def errors(self) -> list[Finding]:
        return [f for f in self.findings if f.level == "error"]

    @property
    def ok(self) -> bool:
        return not self.errors


@dataclass(frozen=True)
class LintContext:
    """What a check needs beyond the raw text: where the directive sits, the
    parsed queue block (None when the file has none), and the injected seams."""
    workspace_root: Path
    repo: str
    state: object | None       # directive_queue_mcp.queue_block.QueueState | None
    seams: SimpleNamespace
    protected: frozenset = frozenset()
    max_behind: int = 200
    dispatch: bool = False     # dispatch-only dry-run checks (commands, tests, paths)
    run_check: bool = False    # may the dispatch checks run the base check command


# A check is `(text: str, path: Path, ctx: LintContext) -> list[Finding]`. Registered
# once, run by both lint() (one file) and lint_all() — the registry is the
# extension point every new check adds one entry to, never a new call site.
CHECKS: list[Callable] = []


def check(fn):
    CHECKS.append(fn)
    return fn


# The twelve `@check` functions (and the text-scanning helpers only they
# need) live in directive_lint_checks.py — kept out of this file so both
# stay under the architecture size ratchet. Imported here, after CHECKS/
# check/Finding/LintContext are defined above, so directive_lint_checks can
# import them back without a circular import; each `@check` on that module's
# functions registers itself onto this module's CHECKS at import time.
from agentflow_loop.directive_lint_rules import _cache_key, _harness_freeze  # noqa: E402,F401
from agentflow_loop import directive_lint_checks  # noqa: E402,F401
from agentflow_loop.directive_lint_checks import (  # noqa: E402,F401 - re-exported for callers
    _assignee_known,
    _branch_staleness,
    _citations,
    _content_lines,
    _depends_on,
    _fenced_markers,
    _in_progress_overlap,
    _model_row,
    _path_tokens,
    _protected_repos,
    _queue_block_wellformed,
    _ref_sha,
    _resolved_ref,
    _row_line,
    _scope_and_criteria,
    _secrets,
    _sections,
    _symbol_refs,
    _verification_section,
)
from agentflow_loop import directive_lint_ratchet_checks  # noqa: E402,F401
# Same late-import pattern: `verification-paths` lives in its own module because
# directive_lint_checks is at the size ratchet — imported here so its `@check`
# registers onto CHECKS at import time.
from agentflow_loop import directive_lint_verification_checks  # noqa: E402,F401
# The -rN revision check gets its own module for the same size-ratchet reason
# directive_lint_checks was split out — same registration shape.
from agentflow_loop import directive_lint_revision_checks  # noqa: E402,F401
# The decompose-candidate nudge: its own module for the same size-ratchet reason.
from agentflow_loop import directive_lint_decompose_checks  # noqa: E402,F401

# Dispatch dry-run checks (command allow-list, base-branch test command,
# base-branch path existence) are kept in their own module for the same size
# ratchet; they register on CHECKS the same way.
from agentflow_loop import directive_lint_dispatch_checks  # noqa: E402,F401

# The approve-time preflight check: same late-import registration.
from agentflow_loop import directive_lint_sandbox_checks  # noqa: E402,F401

# The prose-dep-no-row check: same late-import registration.
from agentflow_loop import directive_lint_prose_dep_checks  # noqa: E402,F401

# The cited-path tree resolution/cache (Lint_Cited_Path_Root): which worktree,
# ref, or checkout a cited path is judged against. Not a @check — the checks
# call into it, and lint() clears its per-run cache below.
from agentflow_loop import directive_lint_tree  # noqa: E402,F401

# The lint_cache.json load/save pair: its own module for the same size-ratchet
# reason - imported here, after Finding/LintResult exist above, so it can
# import them back; re-exported for callers.
from agentflow_loop.directive_lint_cache import (  # noqa: E402,F401 - re-exported
    _load_lint_cache, _save_lint_cache)

check(_harness_freeze)   # `harness-freeze` registers here — the one-way edge
                         # keeps @check out of directive_lint_rules.py


# --- the seams and entry points --------------------------------------------------


def _git(repo_path: Path, *args: str) -> tuple[int, str]:
    """The real git seam, precheck-shaped: (exit code, stdout+stderr)."""
    try:
        r = subprocess.run(["git", "-C", str(repo_path), *args], capture_output=True,
                           text=True, encoding="utf-8", errors="replace",
                           stdin=subprocess.DEVNULL, timeout=60, creationflags=_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return -1, ""
    return r.returncode, (r.stdout or "") + (r.stderr or "")


def _read_text(path) -> str | None:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _directive_files(workspace_root: Path, protected) -> list[tuple[str, Path]]:
    """(repo, path) for every directive in the workspace — protected repos are
    skipped before their text is ever read, the same rule scorecard.collect
    and silver.rows already enforce."""
    from directive_queue_mcp import scanner

    out: list[tuple[str, Path]] = []
    for repo_path in scanner.discover_repos(Path(workspace_root)):
        if repo_path.name in protected:
            continue
        for p in scanner.discover_directive_files(repo_path):
            out.append((repo_path.name, p))
    return out


def default_seams() -> SimpleNamespace:
    """The real filesystem/git seams; tests inject fakes, the same convention
    gates.default_seams() and precheck.default_seams() already use."""
    from agentflow_loop import procs, verify
    from directive_queue_mcp import gates, store

    return SimpleNamespace(
        gates=gates.default_seams(),
        git=_git,
        run=procs.run_killing_tree,
        prepare=verify._prepare,
        cleanup=verify._cleanup,
        read_state=lambda p: store.read_state(p) if Path(p).is_file() else None,
        read_text=_read_text,
        directive_files=_directive_files,
    )


def _protected_default() -> frozenset:
    """The configured protected set; empty when config cannot answer - no repo
    is protected by default (Robert, 2026-10-12)."""
    try:
        from directive_queue_mcp import config as qconfig
        return frozenset(qconfig.PROTECTED_REPOS)
    except Exception:                                # noqa: BLE001
        return frozenset()


def _max_behind() -> int:
    """`[dispatch] max_behind` from this install's settings (the permissive dict
    Dispatch_Hygiene §4.6 documents); 200 when unconfigured or unreadable."""
    try:
        from agentflow_loop import config as lconfig
        dispatch = getattr(lconfig.load(), "dispatch", None) or {}
        return int(dispatch.get("max_behind", 200))
    except Exception:                                # noqa: BLE001 - unconfigured is fine
        return 200


def _lint_test_timeout_s() -> int:
    """`[dispatch] lint_test_timeout_s` for the base-branch test-command dry run;
    300 seconds when unconfigured or unreadable."""
    try:
        from agentflow_loop import config as lconfig
        dispatch = getattr(lconfig.load(), "dispatch", None) or {}
        return int(dispatch.get("lint_test_timeout_s", 300))
    except Exception:                                # noqa: BLE001 - unconfigured is fine
        return 300


def _lint_run_check() -> bool:
    """`[dispatch] lint_run_check`: may a dispatch-mode lint run the directive's
    base check command? Default false — `agentflow lint --dispatch` always runs
    it (the CLI passes run_check=True explicitly) while approve() and the tick
    never do; a subprocess under the approve-time gate reintroduced the
    tick.lock stalls and concurrent suites the 2026-09-27 cleanroom review
    moved out of the default. Setting it true opts every dispatch-mode lint
    in, approve()'s included."""
    try:
        from agentflow_loop import config as lconfig
        dispatch = getattr(lconfig.load(), "dispatch", None) or {}
        return bool(dispatch.get("lint_run_check", False))
    except Exception:                                # noqa: BLE001 - unconfigured is fine
        return False


def lint(path, *, workspace_root=None, repo=None, seams=None, protected=None,
         dispatch: bool = False, run_check: bool | None = None) -> LintResult:
    """Lint one directive file: read once, parse the queue block, run CHECKS.

    `dispatch` adds the dispatch dry-run checks; `run_check` decides whether
    the base check command may actually run (None = the `[dispatch]
    lint_run_check` config, default false)."""
    directive_lint_tree.clear_tree_cache()   # one ls-tree per (root, ref) per run
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return LintResult(path, [Finding(path, None, "read", f"could not read: {exc}")])
    from directive_queue_mcp import queue_block

    state = queue_block.parse(text)
    if workspace_root is None:
        from directive_queue_mcp import config as qconfig
        workspace_root = qconfig.WORKSPACE_ROOT
    workspace_root = Path(workspace_root)
    if repo is None:
        try:
            repo = path.resolve().relative_to(workspace_root.resolve()).parts[0]
        except (ValueError, IndexError):
            repo = ""
    # The configured set plus whatever the caller adds; nothing is built in.
    protected = _protected_default() | frozenset(protected or ())
    ctx = LintContext(workspace_root=workspace_root, repo=repo, state=state,
                      seams=seams or default_seams(), protected=protected,
                      max_behind=_max_behind(), dispatch=dispatch,
                      run_check=_lint_run_check() if run_check is None else run_check)
    findings: list[Finding] = []
    for fn in CHECKS:
        try:
            findings += fn(text, path, ctx)
        except Exception as exc:                     # noqa: BLE001 - a crashed check warns, never gates
            findings.append(Finding(path, None, "check-error",
                                    f"{fn.__name__} failed: {exc}", "warning"))
    return LintResult(path, findings)


def _is_active_status(state: object | None) -> bool:
    """Check if a directive's Status is ACTIVE (not Done or Superseded).

    Directives with no queue block (state is None) are legacy files outside the
    queue - hundreds of them, most long finished - so the default sweep skips them
    (2026-09-26: including them kept the pulse at 551 files / ~790 errors). A full
    `--include-done` sweep still lints them.
    """
    if state is None:
        return False
    status = getattr(state, "status", None)
    # Active statuses are: Draft, Queued, Approved, In progress, Review, Blocked
    # Done and Superseded are terminal: nothing dispatches or merges them again, so a
    # stale branch or an old path on one must not fail doctor (2026-10-03: four
    # Superseded rows held `install-task` behind branch-conflict errors).
    return status not in ("Done", "Superseded")


# `_cache_key` lives in directive_lint_rules; the version term of the key is
# a hash of the lint rule sources (lint_cache_key.rules_version). The cache
# file's load/save pair lives in directive_lint_cache (re-exported above).


def lint_all(workspace_root, *, protected=None, seams=None, include_done: bool = False,
             state_dir: Path | None = None, budget_s: float | None = None,
             stats: dict | None = None) -> list[LintResult]:
    """Lint directives in the workspace; by default only ACTIVE rows.

    Protected repos are never read. Results are cached by (path, mtime, branch head sha).
    Pass include_done=True to lint all directives including Done ones (full workspace sweep).
    `budget_s` (doctor passes one) stops linting cache misses once that many seconds
    are spent, saves the cache, and fills `stats` (total/fresh/deferred/partial) so
    the next pass continues; omitted, the sweep is unbounded. See directive_lint_sweep.
    """
    from agentflow_loop import directive_lint_sweep
    return directive_lint_sweep.sweep(
        workspace_root, protected=protected, seams=seams, include_done=include_done,
        state_dir=state_dir, budget_s=budget_s, stats=stats)


def summary(results: list[LintResult], partition_fn=None) -> str:
    """The one-line digest the doctor line and the brief line share. A
    `docs/lint-baseline.json` in play switches it to the new-vs-recorded
    shape; without one the old line is unchanged."""
    from agentflow_loop import directive_lint_baseline as _lb
    line = _lb.summary_line(results, partition_fn=partition_fn)
    if line is not None:
        return line
    errors = sum(len(r.errors) for r in results)
    warnings = sum(len(r.findings) for r in results) - errors
    if not errors and not warnings:
        return "lint: clean"
    worst = max(results, key=lambda r: (len(r.errors), len(r.findings)))
    return (f"lint: {errors} error(s), {warnings} warning(s) across "
            f"{len(results)} directive(s) (worst: {worst.path.name})")


def _scope_and_criteria_rules(text: str, root: Path) -> list[tuple[str, str]]:
    """(code, message) pairs for the review gate's two lint rules — kept separate
    from lint_scope_and_criteria so the registered check keeps stable codes."""
    from directive_queue_mcp import criteria as qcriteria
    from agentflow_loop import precheck

    out: list[tuple[str, str]] = []
    if qcriteria.criteria_items(text) and not qcriteria.criteria_tests(text):
        out.append(("criteria-tests",
                    "completion criteria carry no <!-- test: <node id> --> tags — "
                    "the review gate cannot existence-check a criterion's test"))
    globs = precheck.scope_paths(text)
    if globs is None:
        return out
    # Match with the gate's own _in_scope, not Path.glob: a trailing `**` yields
    # only directories under pathlib (you'd need `**/*` for files) - the same
    # glob must mean the same thing in the linter and the gate.
    from agentflow_loop.directive_lint_scope_files import scope_files
    files = scope_files(Path(root), untracked=True)
    for glob in globs:
        if not any(precheck._in_scope(rel, [glob]) for rel in files):
            out.append(("scope-glob",
                        f"scope glob {glob!r} matches no files under {root} — "
                        "a typo here blocks its own run as out-of-scope"))
    return out


def lint_scope_and_criteria(directive_text: str, root: Path | str | None = None) -> list[str]:
    """The review gate's two authoring-time warnings — never blocks.

    (a) a `## Completion criteria` list with no `<!-- test: <node id> -->` tags
    at all nudges authors toward the new convention; (b) a `<!-- scope: ... -->`
    glob matching zero files under `root` (the checkout's dir when unset) is a
    typo'd path caught before dispatch rather than after a false "out of scope"
    block on the run itself.
    """
    base = Path(root) if root is not None else Path.cwd()
    return [msg for _code, msg in _scope_and_criteria_rules(directive_text, base)]


def _result_json(result: LintResult) -> dict:
    """The `agentflow lint --json` element — the shape the daily report reads."""
    return {"path": str(result.path),
            "findings": [{"code": f.code, "message": f.message, "level": f.level,
                          "line": f.line} for f in result.findings]}


def _find_by_name(workspace: Path, name: str, repo: str | None):
    """(path, repo) for a bare directive filename: in `--repo`/the cwd's repo
    first, else the unique workspace match. None when there is no single answer."""
    from directive_queue_mcp import scanner

    def in_repo(repo_path: Path) -> Path | None:
        """The one docs/directives file `name` addresses inside repo_path - the
        queue-relative name, the unique basename, or a docs/directives/-prefixed
        path; None on none and ambiguous (the service._find contract)."""
        qname = name.replace("\\", "/")
        if qname.lower().startswith("docs/directives/"):
            qname = qname[len("docs/directives/"):]
        hits = [p for p in scanner.discover_directive_files(repo_path)
                if scanner.queue_name(p).lower() == qname.lower()
                or p.name.lower() == name.lower()]
        return hits[0] if len(hits) == 1 else None

    if repo:
        hit = in_repo(workspace / repo)
        return (hit, repo) if hit is not None else None
    cwd_repo = None
    try:
        cwd_repo = Path.cwd().resolve().relative_to(workspace.resolve()).parts[0]
    except (ValueError, IndexError):
        pass
    if cwd_repo:
        hit = in_repo(workspace / cwd_repo)
        if hit is not None:
            return hit, cwd_repo
    found = [(hit, repo_path.name)
             for repo_path in scanner.discover_repos(workspace)
             if (hit := in_repo(repo_path)) is not None]
    return found[0] if len(found) == 1 else None


def main(settings, args, out=None) -> int:
    """`agentflow lint <directive>|--all [--repo R] [--json] [--dispatch]
    [--new-only] [--update-baseline [--allow-add]]` — exit 1 on any error
    (under --new-only, on any finding not in the baseline)."""
    out = out or sys.stdout
    workspace = Path(getattr(settings, "workspace", "."))
    protected = _protected_default() | frozenset(getattr(settings, "protected", None) or ())
    dispatch = getattr(args, "dispatch", False)
    new_only = getattr(args, "new_only", False)
    update = getattr(args, "update_baseline", False)
    from agentflow_loop import directive_lint_baseline as lb
    usage = lb.usage_error(args)
    if usage:
        print(f"usage: {usage}", file=sys.stderr)
        return 2
    if getattr(args, "all", False):
        if dispatch:
            print("usage: --dispatch cannot be used with --all", file=sys.stderr)
            return 2
        include_done = getattr(args, "include_done", False)
        # No state dir, no cache: never fall back to the cwd (it dropped lint_cache.json in a checkout)
        state_dir = getattr(settings, "state_dir", None)
        state_dir = Path(state_dir) if state_dir and not include_done else None
        results = lint_all(workspace, protected=protected, include_done=include_done,
                          state_dir=state_dir)
        if update:
            return lb.update_all(results, getattr(args, "allow_add", False), out)
        if new_only:
            return lb.new_only_out(results, getattr(args, "json", False), out)
        errors = sum(len(r.errors) for r in results)
        warnings = sum(len(r.findings) for r in results) - errors
        if getattr(args, "json", False):
            print(json.dumps([_result_json(r) for r in results if r.findings], indent=2),
                  file=out)
        else:
            for r in results:
                if not r.findings:
                    continue                    # clean directives stay silent
                print(f"{r.path}:", file=out)
                for f in r.findings:
                    print(f"  {f.level}: [{f.code}] {f.message}"
                          + (f" (line {f.line})" if f.line else ""), file=out)
            print(f"{len(results)} directive(s), {errors} error(s), {warnings} warning(s)",
                  file=out)
        return 1 if errors else 0
    target = getattr(args, "target", None)
    if not target:
        print("usage: agentflow lint <directive> | --all", file=sys.stderr)
        return 2
    path = Path(target)
    repo = getattr(args, "repo", None)
    if not path.is_file():
        found = _find_by_name(workspace, target, repo)
        if found is None:
            print(f"lint: no single directive named {target!r}"
                  + (f" in {repo}" if repo else " — pass --repo"), file=sys.stderr)
            return 2
        path, repo = found
    if repo is None:
        try:
            repo = path.resolve().relative_to(workspace.resolve()).parts[0]
        except (ValueError, IndexError):
            repo = ""
    result = lint(path, workspace_root=workspace, repo=repo, protected=protected,
                  dispatch=dispatch, run_check=dispatch)
    if new_only:
        return lb.new_only_out([result], getattr(args, "json", False), out)
    if getattr(args, "json", False):
        print(json.dumps([_result_json(result)], indent=2), file=out)
    else:
        for f in result.findings:
            print(f, file=out)
        print(f"{path.name}: {len(result.errors)} error(s), "
              f"{len(result.findings) - len(result.errors)} warning(s)", file=out)
    return 0 if result.ok else 1
