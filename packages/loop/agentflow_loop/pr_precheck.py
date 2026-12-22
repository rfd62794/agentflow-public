"""`agentflow pr-precheck`: the free check that runs before any agent spends on a PR.

The night of 2026-12-12 the lanes paid model time to find failures a script
finds in seconds: a PR on a base far behind main, `janitor.py` grown past the
600-line ratchet, `reboot-report.jsonl` written without a ledger registry
row. Each was found only by a full suite run, then a builder run to fix it,
then another full run. This module answers those questions first, with git
plumbing and a handful of fast structural tests, so an agent starts only on a
PR that has a real problem left to solve - or starts on the named one.

Three checks, each a finding with the fix in plain words:

- **base**: how far the ref is behind the base and whether merging the base
  in conflicts (`git merge-tree --write-tree` into a scratch object dir; the
  repo's store and working tree are never touched). A conflict is an error;
  distance alone is a warning past `max_behind`.
- **size**: every source file the PR changes, measured in the merged tree,
  against the 600-line ratchet (`test_architecture.SIZE_LIMIT`) and the
  tree's own `docs/architecture/violations-baseline.txt`.
- **structural**: the repo-wide deterministic tests (the size and import
  ratchets, the ledger registry, the verb list, docs that name verbs, agent
  and pipeline defs, hidden subprocesses) run on an export of the merged
  tree - seconds, not the full suite. Only the listed paths that exist in
  the tree run, so another repo simply runs fewer (or passes `--test`).

Read-only and model-free; the only processes are git and one pytest.
"""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path

from agentflow_loop import janitor_winrm, repo_env, rfd_publish, rfd_scratch, stale

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

DEFAULT_BASE = "origin/main"
SIZE_LIMIT = 600                       # test_architecture.SIZE_LIMIT
BASELINE = "docs/architecture/violations-baseline.txt"
DEFAULT_MAX_BEHIND = 50
TEST_TIMEOUT_S = 300

# Repo-wide tests that need no fixture state, no network and no model: the
# repeat offenders of the 2026-12 full runs. Each runs in well under a second.
STRUCTURAL_TESTS = (
    "packages/core/tests_core/test_architecture.py",
    "packages/loop/tests_loop/test_ledgers.py::test_registry_complete",
    "packages/loop/tests_loop/test_cli_lazy.py",
    "packages/loop/tests_loop/test_docs_quickstart.py",
    "packages/loop/tests_loop/test_docs_links.py",
    "packages/loop/tests_loop/test_lane_personas.py",
    "packages/loop/tests_loop/test_no_popups.py",
    "packages/loop/tests_loop/test_idle_by_default.py",
    "packages/agents/tests_agents/test_agent_types.py",
    "packages/agents/tests_agents/test_pipelines.py",
    "packages/devin/tests_devin/test_no_bare_devin_list.py",
)

# The module dirs test_architecture.MODULES walks for the size ratchet (kept
# equal by test_pr_precheck.test_source_dirs_match_the_architecture_test).
SOURCE_DIRS = (
    "packages/agents/agentflow_agents", "packages/board/agentflow_board",
    "packages/budget/agentflow_budget", "packages/chat/agentflow_chat",
    "packages/free/agentflow_free", "packages/loop/agentflow_loop",
    "packages/models/agentflow_models",
    "packages/web/agentflow_web", "packages/queue/directive_queue_mcp",
    "packages/devin/devin_cli_mcp", "packages/core/agentflow_core",
)
_OID_RE = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
_FAILED_RE = re.compile(r"^(FAILED|ERROR) (\S+)", re.M)
_SUMMARY_RE = re.compile(r"=+ (.+ in [\d.]+s.*?) =+\s*$", re.M)


@dataclass
class Finding:
    check: str                 # "base" | "size" | "structural"
    level: str                 # "error" (an agent would fail on it) | "warn"
    message: str
    fix: str = ""
    blocking: bool = False     # a rule broken in the tree itself (the review stops on it)


@dataclass
class Report:
    ref: str
    base: str
    head: str = ""
    behind: int = 0
    tree: str = ""             # "merged" | "ref" - which tree size/structural read
    findings: list[Finding] = field(default_factory=list)
    tests_run: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not any(f.level == "error" for f in self.findings)

    def to_dict(self) -> dict:
        return {**asdict(self), "ok": self.ok}


def _git(repo, *args, env=None):
    return rfd_publish._git(repo, *args, env=env)


def _sha(repo, ref, git) -> str:
    code, out = git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    return out.split()[0] if code == 0 and out.split() else ""


def _blob_text(repo, tree: str, path: str, git, env=None) -> str | None:
    code, out = git(repo, "cat-file", "-p", f"{tree}:{path}", env=env)
    return out if code == 0 else None


def _blob_line_count(repo, tree: str, path: str, env=None) -> int | None:
    """Lines in `tree:path`, counted as test_architecture counts them (the git
    seam strips its output, which would drop leading blank lines)."""
    try:
        r = subprocess.run(["git", "-C", str(repo), "cat-file", "-p", f"{tree}:{path}"],
                           capture_output=True, timeout=60, stdin=subprocess.DEVNULL,
                           env=dict(env or repo_env.clean_env(repo)), creationflags=_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    return len(r.stdout.decode("utf-8", errors="replace").splitlines())


def _is_source(path: str) -> bool:
    return path.endswith(".py") and any(path.startswith(d + "/") for d in SOURCE_DIRS)


def _changed_paths(repo, base_sha: str, head: str, git) -> list[str] | None:
    code, out = git(repo, "diff", "--name-only", "--diff-filter=AMR", f"{base_sha}...{head}")
    return [p for p in out.splitlines() if p.strip()] if code == 0 else None


def check_base(repo, head: str, base_sha: str, base: str, git, env,
               max_behind: int) -> tuple[int, str, list[Finding]]:
    """(behind, merged tree oid or "", findings) for `head` against the base."""
    findings: list[Finding] = []
    code, out = git(repo, "rev-list", "--count", f"{head}..{base_sha}")
    behind = int(out.split()[0]) if code == 0 and out.split() and out.split()[0].isdigit() else 0
    if code != 0 or not (out.split() and out.split()[0].isdigit()):
        findings.append(Finding("base", "error", f"rev-list failed: {out or f'exit {code}'}",
                                "fetch the base and the branch, then rerun"))
    code, out = git(repo, "merge-tree", "--write-tree", base_sha, head, env=env)
    first = out.splitlines()[0].strip() if out.splitlines() else ""
    tree = first if code in (0, 1) and _OID_RE.match(first) else ""
    paths = stale._conflicted_paths(out) if code == 1 and tree else []
    if (code in (0, 1) and not tree) or (code == 1 and not paths):
        # Not a merge result: merge-tree failed (an unreadable store reads as
        # exit 1 too). A gate that cannot answer holds; it never guesses clean.
        findings.append(Finding("base", "error", f"merge-tree failed: {out or f'exit {code}'}",
                                "fetch the base and the branch, then rerun"))
        tree = ""
    elif code == 1:
        code_paths = [p for p in paths if not p.startswith("docs/directives/")]
        if code_paths:
            findings.append(Finding(
                "base", "error",
                f"merging {base} in conflicts: {', '.join(code_paths)}",
                f"merge {base} into the branch and resolve those files before any review or run"))
        else:
            findings.append(Finding(
                "base", "warn", f"queue-block-only conflicts with {base}: {', '.join(paths)}",
                "take the base's copy of the directive files when resyncing"))
        tree = ""
    elif code not in (0, 1):
        findings.append(Finding("base", "error", f"merge-tree failed: {out or f'exit {code}'}",
                                "fetch the base and the branch, then rerun"))
    if behind > max_behind:
        findings.append(Finding(
            "base", "warn", f"{behind} commits behind {base}",
            f"merge {base} in first, so the review and the test run see today's code"))
    return behind, tree, findings


def check_size(repo, tree: str, paths: list[str], git, env=None) -> list[Finding]:
    """Changed source files at or over SIZE_LIMIT lines that the tree's baseline
    does not list (the same rule as test_no_new_oversized_files)."""
    baseline_text = _blob_text(repo, tree, BASELINE, git, env) or ""
    listed = {line.split(": ", 1)[1] for line in baseline_text.splitlines()
              if line.startswith("size: ")}
    findings = []
    for path in paths:
        if not _is_source(path) or path in listed:
            continue
        lines = _blob_line_count(repo, tree, path, env)
        if lines is None:
            # An A/M/R path is in the measured tree (a delete against it would
            # have been a conflict): unreadable means the gate cannot answer.
            findings.append(Finding("size", "error", f"could not read {path} to measure it",
                                    "fetch the branch and rerun"))
        elif lines >= SIZE_LIMIT:
            findings.append(Finding(
                "size", "error", f"{path} is {lines} lines (limit {SIZE_LIMIT})",
                "move a cohesive part into its own module; do not add it to the baseline",
                blocking=True))
    return findings


def _export(repo, tree: str, dest: Path, git_env) -> bool:
    """Write `tree` as plain files under dest (git archive, no checkout)."""
    env = dict(git_env or repo_env.clean_env(repo))
    try:
        r = subprocess.run(["git", "-C", str(repo), "archive", "--format=tar", tree],
                           capture_output=True, timeout=120, env=env,
                           stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return False
    if r.returncode != 0:
        return False
    try:
        with tarfile.open(fileobj=io.BytesIO(r.stdout)) as tar:
            tar.extractall(dest, filter="data")
    except (tarfile.TarError, OSError):
        return False
    return True


def run_structural(repo, tree: str, tests: list[str], git, git_env,
                   runner=None) -> tuple[list[str], list[Finding]]:
    """Run the listed tests that exist in `tree` on an export of it.

    `runner(argv, cwd, env) -> (code, output)` is the seam tests fake."""
    present = [t for t in tests
               if _blob_text(repo, tree, t.split("::", 1)[0], git, git_env) is not None]
    if not present:
        return [], [Finding("structural", "warn",
                            "none of the structural test targets exist in this tree",
                            "pass --test <path> for this repo's own fast checks")]
    tmp = Path(tempfile.mkdtemp(prefix="pr-precheck-"))
    try:
        if not _export(repo, tree, tmp, git_env):
            return present, [Finding("structural", "error", "could not export the tree to test",
                                     "rerun; if it repeats, run the listed tests by hand")]
        pkgs = [str(p) for p in sorted((tmp / "packages").glob("*")) if p.is_dir()]
        env = dict(os.environ, PYTHONPATH=os.pathsep.join(pkgs), PYTHONUTF8="1",
                   PYTHONDONTWRITEBYTECODE="1")
        # The caller's PYTEST_ADDOPTS is its own session's pin (`-o addopts`
        # never overrides it): an inherited --basetemp would be rm -rf'd here.
        env.pop("PYTEST_ADDOPTS", None)
        argv = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                "-o", "addopts=-p anyio -p timeout", *present]
        code, out = (runner or _run)(argv, tmp, env)
    finally:
        try:
            janitor_winrm.rmtree(tmp)
        except Exception:                                    # noqa: BLE001
            pass
    if code == 0:
        return present, []
    failed = [m.group(2) for m in _FAILED_RE.finditer(out)]
    summary = _SUMMARY_RE.findall(out)
    msg = ("; ".join(failed[:5]) + (f" (+{len(failed) - 5} more)" if len(failed) > 5 else "")
           if failed else (summary[-1] if summary else f"pytest exit {code}: {out[-300:]}"))
    return present, [Finding("structural", "error", f"structural tests failed: {msg}",
                             "fix these before a full run; each names its own rule",
                             # FAILED only: a collection ERROR can be this
                             # interpreter's missing dependency, not the branch.
                             blocking=any(m.group(1) == "FAILED"
                                          for m in _FAILED_RE.finditer(out)))]


def _run(argv, cwd, env) -> tuple[int, str]:
    try:
        r = subprocess.run(argv, cwd=str(cwd), env=env, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=TEST_TIMEOUT_S,
                           stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    except subprocess.TimeoutExpired:
        return -1, f"timed out after {TEST_TIMEOUT_S}s"
    except OSError as exc:
        return -1, str(exc)
    return r.returncode, r.stdout + r.stderr


def precheck(repo, ref: str, base: str = DEFAULT_BASE, *, tests=STRUCTURAL_TESTS,
             run_tests: bool = True, max_behind: int = DEFAULT_MAX_BEHIND,
             git=None, runner=None) -> Report:
    """The whole pre-check for `ref` against `base`; never raises."""
    git = git or _git
    repo = Path(repo)
    report = Report(ref=ref, base=base)
    head, base_sha = _sha(repo, ref, git), _sha(repo, base, git)
    if not head or not base_sha:
        missing = ref if not head else base
        report.findings.append(Finding("base", "error", f"{missing} does not resolve",
                                       "fetch it (git fetch origin <branch>) and rerun"))
        return report
    report.head = head
    with rfd_scratch.scratch_objects_env(repo, git) as env:
        if env is None:
            # No scratch dir means merge-tree would write into the real store.
            report.findings.append(Finding("base", "error", "could not find the git dir",
                                           "run it from inside the checkout (or pass --repo)"))
            return report
        report.behind, merged, found = check_base(repo, head, base_sha, base, git, env,
                                                  max_behind)
        report.findings += found
        tree = merged or head
        which = "merged" if merged else "ref"
        code, out = git(repo, "cat-file", "-t", tree, env=env)
        if code != 0 or out.strip() not in ("tree", "commit"):
            report.findings.append(Finding("base", "error", f"cannot read the {which} tree",
                                           "fetch the branch and rerun"))
            return report
        report.tree = which
        paths = _changed_paths(repo, base_sha, head, git)
        if paths is None:
            report.findings.append(Finding("size", "error", "could not list the changed files",
                                           "fetch the base and the branch, then rerun"))
        else:
            report.findings += check_size(repo, tree, paths, git, env)
        if run_tests and tests:
            report.tests_run, found = run_structural(repo, tree, list(tests), git, env, runner)
            report.findings += found
    return report


def render(report: Report) -> str:
    head = report.head[:12] or "?"
    lines = [f"pr-precheck {report.ref} @ {head} vs {report.base}: "
             + ("OK" if report.ok else "FIX FIRST")
             + f" ({report.behind} behind; {len(report.tests_run)} structural test targets"
             + f" on the {report.tree or '?'} tree)"]
    for f in report.findings:
        lines.append(f"  [{f.level}] {f.check}: {f.message}" + (f" -> {f.fix}" if f.fix else ""))
    return "\n".join(lines)


def main(args) -> int:
    """CLI body: exit 0 clean (warnings allowed), 1 on an error finding."""
    tests = list(args.test) if args.test else list(STRUCTURAL_TESTS)
    report = precheck(args.repo, args.ref, args.base, tests=tests,
                      run_tests=not args.no_tests, max_behind=args.max_behind)
    if args.test and not args.no_tests and not report.tests_run and report.tree:
        report.findings.append(Finding("structural", "error",
                                       "none of the --test targets exist in this tree",
                                       "check the paths (repo-relative, as pytest takes them)"))
    print(json.dumps(report.to_dict(), indent=2) if args.json else render(report))
    return 0 if report.ok else 1
