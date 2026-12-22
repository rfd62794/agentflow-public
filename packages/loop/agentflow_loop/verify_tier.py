"""Tiered verification: the pure gate that decides which suite a diff needs.

A "full" run is the default - the merged-tree full pytest suite the merge gate
has always required (docs/VERIFY.md). A diff that provably cannot reach outside
one package's tests may take "targeted" (DEFAULT_SUITE plus that package's
tests_<pkg> path); a diff confined to test dirs may take "test-only" (scoped
pytest on the owning package's test dir only). Every scoped pytest suite also
carries the repo's guard tests (GUARD_TEST_NAMES plus configured extras),
deduplicated when the package test dir already collects them. An all-docs
diff takes "docs" (the deterministic directive lint) or "skip" when it is
provably zero-behavior (no directive file to lint, every file inert) and earns
no check at all; neither carries guards - a docs-shaped diff cannot trip them.
Docs-shaped means the DOCS_GLOBS allowlist only (docs/directives/**,
docs/notes/**, root README.md/CHANGELOG.md/STATUS.md; .md/.txt; exact-case;
never runtime text under packages/, .devin/, .claude/). A "scaffold" tier exists for new-project bootstrap
diffs: the interpreter's byte-compile sweep instead of a repo suite that does
not exist yet - reachable only by declaration and only on a diff the gate
itself puts at skip/docs (a scaffold declaration on a code or test diff
resolves to "full": compileall proves nothing a pytest run would).
Everything else is "full".

The gate is pure and fail-closed: a protected repo, an unreadable diff, an
empty file list, a binary (`-`) numstat line, a held path and the verification
or queue-write machinery itself all resolve to "full" - a scoped run can never
prove the checker. Held (merge_ready.HOLD_PATHS) and machinery paths are
checked BEFORE the docs/test shapes, so an AGENTS.md or requirements*.txt
edit can never ride the docs/skip tiers: the class is intent, the path is
reality (the change-classes directive's protected-path override).

A directive's `| Change class |` row (or a verify request's `tier`) may
declare one of CLASSES; the effective tier is the stricter of the class's
floor (_CLASS_FLOOR) and the diff-derived tier - undeclared diffs behave
exactly as before, an unknown class floors at "full", and every doubt
resolves upward, never downward. It lives here, not in verify.py, so
verify() keeps taking an explicit `suite:` and stays tier-agnostic (the
600-line ratchet).
"""

from __future__ import annotations

import fnmatch
import os
import shlex
import subprocess
import sys
from dataclasses import dataclass

from agentflow_loop import lint_scope, merge_ready
from agentflow_loop.verify import DEFAULT_SUITE
from agentflow_loop.verify_guards import (  # noqa: F401 - re-exported gate API
    GUARD_TEST_NAMES,
    _clean_targets,
    configured_guard_tests,
    discovered_guard_tests,
    guard_tests_for,
    head_guard_tests,
    union_test_targets,
)

TIERS = ("full", "targeted", "test-only", "docs", "skip", "scaffold")

# The declared change classes a directive's `| Change class |` row or a verify
# request's `tier` may carry (the change-classes directive, 2026-11-17).
CLASSES = ("skip", "docs", "test-only", "patch", "feature", "scaffold", "full")

# The scaffold tier's check list (directive item 5): a new-project bootstrap
# diff has no repo suite yet, so the check is the interpreter's own
# byte-compile sweep over the merged tree - syntax validity plus the
# integrity check inside verify(), kept deliberately small. The lane's own
# interpreter runs it (like the docs tier's lint_scope command): a verify
# worktree's venv may not carry agentflow_loop but always has compileall.
SCAFFOLD_CHECK = '-m compileall -q -x "\\.venv|node_modules|\\.git" .'

# The docs tier's lightweight check is the deterministic directive lint (the
# integrity check still runs inside verify() on every tier, verify.py:511).
# DOCS_SUITE documents the legacy unscoped command: `lint --all` let one broken
# directive anywhere in the workspace veto every docs-only branch. The tier now
# runs lint_scope's scoped command instead (classify below) - the branch's own
# directive files still veto, every other file's errors are a note. Kept under
# this name because other code and tests import it.
DOCS_SUITE = "uv run agentflow lint --all"

# An unmeasured targeted/docs footprint: much smaller than the full suite's
# DEFAULT_MIN_RAM_GB (verify_ledger.py) so a scoped run is not starved by the
# full suite's measured trough.
SCOPED_MIN_RAM_GB = 2.0

_MAX_FILES = 10            # targeted requires 1 <= files < this ...
_MAX_LINES = 500           # ... and a --numstat total below this

# Tier strictness, weakest to strongest. `test-only` outranks `docs` (a real
# pytest run beats the lint). `scaffold` (a tree-wide byte-compile) is NOT
# comparable with `test-only`/`targeted` - neither proves what the other does -
# so its rank only orders it above skip/docs, and every comparison goes through
# tier_meets(), which treats the incomparable pairs as unmet (fail closed).
_TIER_RANK = {"skip": 0, "docs": 1, "scaffold": 2, "test-only": 3,
              "targeted": 4, "full": 5}

# The only diff-derived tiers a scaffold declaration may stand in for (PR
# #1107 review: a scaffold floor on a targeted diff once ran compileall only;
# re-review: on a `docs` diff - one that touches directive files - it skipped
# the directive lint, so `docs` is not in the set and escalates to full).
_SCAFFOLD_OVER = ("skip", "scaffold")

# Each declared change class's floor - its side of the combined verdict.
# `patch` floors at `docs` (a small claim the diff still decides above);
# `feature` and `full` demand the full suite outright.
_CLASS_FLOOR = {"skip": "skip", "docs": "docs", "patch": "docs",
                "test-only": "test-only", "scaffold": "scaffold",
                "feature": "full", "full": "full"}

# Paths a scoped run can never prove: the verification and queue-write
# machinery itself, by containing directory and basename pattern.
_MACHINERY = {
    "agentflow_loop": ("verify*.py", "integrity.py", "merge_ready.py",
                        "safe_merge.py", "evidence.py", "precheck*.py",
                        "merge_defer.py", "merge_peer_evidence.py",
                        "merge_review.py", "review_step.py",
                        "lint_scope.py", "affected_tests.py"),
    "directive_queue_mcp": ("queue_block.py", "queue_state.py", "store.py",
                            "service.py", "gates.py", "sandbox.py",
                            "testing_shard.py", "testing_metrics.py",
                            "shard_drive.py", "shard_record.py"),
}


@dataclass(frozen=True)
class TierResult:
    """The gate's answer: the tier and, for `targeted`, the resolved suite
    command. `suite` is "" for `full` (verify()'s own resolution stands) and
    for `docs` (its check is not a pytest line; DOCS_SUITE names it)."""
    tier: str
    suite: str = ""


def _package_of(path: str) -> str | None:
    """The `packages/<pkg>` a path lives under, or None for anything else."""
    parts = path.split("/")
    return parts[1] if len(parts) > 2 and parts[0] == "packages" and parts[1] \
        else None


def _held(path: str) -> bool:
    """True when the path matches any merge_ready.HOLD_PATHS class - the
    constant itself, so the hold list exists in exactly one place."""
    return any(fnmatch.fnmatch(path, pattern)
               for _label, patterns in merge_ready.HOLD_PATHS
               for pattern in patterns)


def _machinery(path: str) -> bool:
    """True when the path is part of the checker or the queue-write machinery -
    a scoped run cannot prove the checker, so the checker always gets full."""
    parts = path.split("/")
    name = parts[-1]
    return any(pkg in parts
               and any(fnmatch.fnmatch(name, p) for p in patterns)
               for pkg, patterns in _MACHINERY.items())


# The docs tier's allowlist (Verify_Lane_Width P1, 3.1.1(b)): the only paths
# that may ever classify docs/skip. `.md`/`.txt` only, matched exact-case
# (fnmatch.fnmatch folds case on Windows: `docs/NOTES/x.md` must not match).
DOCS_GLOBS = ("docs/directives/**", "docs/notes/**", "README.md",
              "CHANGELOG.md", "STATUS.md")
_DOCS_SUFFIXES = (".md", ".txt")
# Runtime text the code reads (personas, prompt defs, SKILL.md, the repo
# manager prompt): never docs-shaped, whatever a glob says.
_RUNTIME_ROOTS = ("packages/", ".devin/", ".claude/")
_RUNTIME_FILES = ("docs/repo_manager_prompt.md",)


def runtime_doc(path: str) -> bool:
    """A `.md`/`.txt` file the code reads at runtime - under packages/,
    .devin/ or .claude/, or a named runtime file. Never docs-shaped."""
    return path.endswith(_DOCS_SUFFIXES) and (
        path.startswith(_RUNTIME_ROOTS) or path in _RUNTIME_FILES)


def narrow_globs(configured, log=None) -> tuple | None:
    """`[verify.router] docs_globs` may only NARROW DOCS_GLOBS: a configured
    glob is kept when it equals a default glob or sits inside a default
    `<dir>/**` glob's directory; a wider one (`**/*.md`) is ignored with a
    log line. None when nothing narrowing is configured (the default stands)."""
    if not isinstance(configured, (list, tuple)):
        return None
    kept = []
    for raw in configured:
        glob = str(raw or "").strip()
        inside = glob in DOCS_GLOBS or any(
            d.endswith("/**") and glob.startswith(d[:-2])
            and len(glob) > len(d) - 2 for d in DOCS_GLOBS)
        if inside:
            kept.append(glob)
        elif log is not None:
            log(f"verify-router: docs_globs entry {glob!r} is wider than the "
                "default allowlist - ignored (docs_globs may only narrow)")
    return tuple(kept) if kept else None


def _docs_shaped(path: str, globs=None) -> bool:
    """The docs tier's allowlist: a `.md`/`.txt` file matching DOCS_GLOBS
    exact-case (and, when `globs` narrows it, a configured glob too), never
    runtime text under packages/, .devin/, .claude/ or a named runtime file."""
    if not path.endswith(_DOCS_SUFFIXES) or runtime_doc(path):
        return False
    if not any(fnmatch.fnmatchcase(path, g) for g in DOCS_GLOBS):
        return False
    return globs is None or any(fnmatch.fnmatchcase(path, g) for g in globs)


def _zero_behavior(path: str) -> bool:
    """Provably zero-behavior even to the docs lint: docs/**/*.md outside the
    directive files the lint judges (that exclusion is applied by the caller
    through lint_scope.own_directives), STATUS.md, and root-level *.md/*.txt.
    A docs-shaped file anywhere else - a package README, a prompt def, a
    SKILL.md the code reads at runtime, and docs/ toml/json/txt data that
    tests load - keeps the docs tier's check: it is not provably inert."""
    return (path.startswith("docs/") and path.endswith(".md")) \
        or path == "STATUS.md" \
        or ("/" not in path and (fnmatch.fnmatch(path, "*.md")
                                 or fnmatch.fnmatch(path, "*.txt")))


def _test_scope(path: str) -> str | None:
    """The pytest target a test-only path belongs to, or None when the path
    is not provably test code: a `tests/`/`tests_*/`/`fixtures/` dir at the
    repo root or directly under `packages/<pkg>/`. A stray `test_*.py` or
    `conftest.py` outside those dirs and a `fixtures/` dir buried in source
    both fail closed - source-shape fixtures can be runtime data."""
    parts = path.split("/")
    if len(parts) > 3 and parts[0] == "packages":
        pkg, sub = parts[1], parts[2]
        if sub == "tests" or sub.startswith("tests_"):
            return f"packages/{pkg}/{sub}"
        if sub == "fixtures":
            return f"packages/{pkg}/tests_{pkg}"
        return None
    if parts[0] in ("tests", "fixtures") or parts[0].startswith("tests_"):
        return parts[0]
    return None


def _derived(files, numstat: str | None, docs_globs=None) -> tuple:
    """The diff's own tier plus the scope the tier needs (the test dirs for
    test-only, the package for targeted, else None). Any doubt resolves to
    ("full", None): an unmeasurable diff cannot be trusted."""
    if all(_docs_shaped(f, docs_globs) for f in files):
        # docs-shaped with no directive file to lint and every file provably
        # inert earns `skip` - no suite at all. A directive file keeps `docs`
        # (the lint has real targets); a non-inert docs-shaped file does too.
        if lint_scope.own_directives(files) \
                or not all(_zero_behavior(f) for f in files):
            return "docs", None
        return "skip", None
    # A diff confined to test dirs scopes to exactly the dirs it touched -
    # the source suite never runs. `*` crosses `/` in fnmatch, so a .md test
    # fixture is test-shaped here even though _docs_shaped would also claim it.
    scopes = {_test_scope(f) for f in files if f != "STATUS.md"}
    if scopes and None not in scopes:
        return "test-only", sorted(scopes)
    total = _numstat_total(numstat)
    if total is None or len(files) >= _MAX_FILES or total >= _MAX_LINES:
        return "full", None
    # Every touched path must live under exactly one packages/<pkg>/ - its
    # source and its own tests_<pkg> together. The sole tolerated repo-root
    # file is STATUS.md (the In flight row a branch updates as it works).
    pkgs = {_package_of(f) for f in files if f != "STATUS.md"}
    if len(pkgs) != 1 or None in pkgs:
        return "full", None
    return "targeted", pkgs.pop()


def _numstat_total(numstat: str | None) -> int | None:
    """Added + deleted lines summed over `git diff --numstat` output, or None
    when the shape is unreadable - a `-` binary line, a blank report on a
    non-empty diff, a failed diff. An unmeasurable diff cannot be trusted."""
    if not numstat or not numstat.strip():
        return None
    total = 0
    for line in numstat.splitlines():
        if not line.strip():
            continue
        cols = line.split("\t")
        if len(cols) < 3 or not cols[0].isdigit() or not cols[1].isdigit():
            return None
        total += int(cols[0]) + int(cols[1])
    return total


def class_floor(declared) -> str:
    """The minimum tier a declared change class demands - its side of the
    combined verdict. `patch` floors at `docs` (a small claim the diff still
    decides above); `feature` and `full` demand the full suite; a bare tier
    name ("targeted") floors at itself. Anything unrecognized floors at
    "full": an unknown class can never weaken the gate."""
    name = str(declared or "").strip()
    if name in _CLASS_FLOOR:
        return _CLASS_FLOOR[name]
    return name if name in _TIER_RANK else "full"


def tier_rank(tier: str) -> int:
    """A tier's strictness rank; -1 for an unknown tier. Floor checks go
    through tier_meets(), which also handles scaffold's incomparability."""
    return _TIER_RANK.get(tier, -1)


def tier_meets(ran, floor) -> bool:
    """True when a run at tier `ran` satisfies a `floor` tier. An unknown
    `ran` (or floor) never does; `full` meets every known floor; `scaffold`
    and the scoped pytest tiers (test-only/targeted) never meet each other's
    floors - a byte-compile is not a test run and a package's tests are not a
    tree-wide compile - so either pairing fails closed."""
    ran, floor = str(ran or "").strip(), str(floor or "").strip()
    if ran not in _TIER_RANK or floor not in _TIER_RANK:
        return False
    if ran == "full":
        return True
    if floor == "scaffold":
        return ran == "scaffold"
    if ran == "scaffold":
        return floor in _SCAFFOLD_OVER
    return _TIER_RANK[ran] >= _TIER_RANK[floor]


def tier_for(files, numstat: str | None, repo: str, declared=None,
             docs_globs=None, guard_tests=None) -> TierResult:
    """Classify a branch's diff: (tier, resolved suite).

    `files` is `git diff --name-only <base>...<head>` output split to a list and
    `numstat` the raw `git diff --numstat <base>...<head>` output (None on
    failure) - the same merge-base diff verify.py records as `scope`. Any doubt
    resolves to "full".

    `declared` is the directive's `| Change class |` value (or a verify
    request's tier): the effective tier is the stricter of the class's floor
    and the diff-derived tier. None means undeclared - the diff's own verdict,
    exactly the pre-class behavior. `docs_globs` is narrow_globs()' answer
    for `[verify.router] docs_globs` (None = the default allowlist).
    `guard_tests` is the repo's invariant pytest-target set; every scoped
    pytest suite carries it, with targets a scoped directory already
    collects deduplicated."""
    files = [str(f).strip() for f in (files or []) if str(f).strip()]
    guard_tests = _clean_targets(guard_tests or [])
    if repo in merge_ready.PROTECTED or not files:
        return TierResult("full")
    # The protected-path override precedes every shape: a held or machinery
    # path is "full" regardless of what the rest of the diff looks like or
    # what class was declared (the class is intent, the path is reality).
    if any(_held(f) or _machinery(f) for f in files):
        return TierResult("full")
    derived, scope = _derived(files, numstat, docs_globs)
    declared = str(declared or "").strip() or None
    floor = class_floor(declared) if declared else derived
    if floor == "scaffold":
        # scaffold stands in only for a diff the gate puts at skip/docs; on a
        # test, targeted or full diff it is incomparable - escalate to full.
        effective = "scaffold" if derived in _SCAFFOLD_OVER else "full"
    else:
        effective = derived if tier_meets(derived, floor) else floor
    if effective == "test-only" and isinstance(scope, list):
        targets = union_test_targets(scope, guard_tests)
        return TierResult("test-only", f"{DEFAULT_SUITE} {' '.join(targets)}")
    if effective == "scaffold":
        return TierResult("scaffold")
    if effective == "targeted" and effective == derived:
        base = f"packages/{scope}/tests_{scope}"
        targets = union_test_targets([base], guard_tests)
        return TierResult("targeted", f"{DEFAULT_SUITE} {' '.join(targets)}")
    if effective in ("skip", "docs"):
        return TierResult(effective)
    # A floor that names a scope (test-only/targeted) on a diff that cannot
    # supply it, or an effective "full": doubt resolves upward.
    return TierResult("full")


def _windows() -> bool:
    return os.name == "nt"


def _cmdline(*argv: str) -> str:
    """argv as the one command string verify's _run executes. verify_setup_env
    hands a string to CreateProcess verbatim on Windows, which reads POSIX
    single quotes (shlex.quote) as part of the file name - a quoted
    interpreter path never ran, so the docs and scaffold tiers could not run there (2026-12-01
    evidence AgentFlow__89b7a8106fcb: WinError 2). Windows therefore gets
    CreateProcess/cmd quoting (list2cmdline); POSIX keeps shlex quoting, which
    _run shlex.splits back."""
    return subprocess.list2cmdline(argv) if _windows() else shlex.join(argv)


def diff_scope(git, repo_root, base_ref: str, head_ref: str,
               remote: str = "origin"):
    """(files, numstat) for `base_ref...head_ref` on the `remote` refs (default
    origin; the lane passes the canonical remote) after a fetch - the same merge-base diff verify.py:397 and precheck.py:176 record.
    numstat is None when its diff failed: tier_for() reads that as `full`.
    `git` is the lane's seam: git(repo_root, *args) -> (code, out).
    `--no-renames` on both: with rename detection a `git mv RULES.md
    docs/x.md` lists only the new path, so the held source path never reaches
    the protected-path override (PR #1107 review) - a rename must classify as
    the delete + add it is."""
    git(repo_root, "fetch", "-q", remote)
    code, out = git(repo_root, "diff", "--name-only", "--no-renames",
                    f"{base_ref}...{head_ref}")
    files = [line.strip() for line in out.splitlines() if line.strip()] \
        if code == 0 else []
    code, out = git(repo_root, "diff", "--numstat", "--no-renames",
                    f"{base_ref}...{head_ref}")
    return files, (out if code == 0 else None)


def classify(git, repo_root, repo: str, base_ref: str, head_ref: str,
             remote: str = "origin", declared=None, docs_globs=None,
             settings=None):
    """(tier, suite, files): the gate's verdict on this diff, the suite command
    to run (None means verify()'s own resolution - the `full` path, and also
    `skip`, whose "no suite" verify() resolves itself), and the file list the
    gate saw. `declared` is the change class the row/request carried (a
    `| Change class |` value or `--tier` name); the returned tier is the
    combined verdict - stricter of the class floor and the diff. `settings`
    supplies the lane's [verify] guard_tests. Called inside the lane, before
    the suite runs - verify() stays tier-agnostic."""
    files, numstat = diff_scope(git, repo_root, base_ref, head_ref, remote)
    result = tier_for(files, numstat, repo, declared=declared,
                      docs_globs=docs_globs,
                      guard_tests=guard_tests_for(
                          repo_root, repo, settings,
                          discovered=head_guard_tests(git, repo_root, head_ref)))
    if result.tier != "full" and merge_ready.hold_reason(list(files)):
        # Any merge_ready HOLD path is full for every caller (the lane, the
        # PR scan, the router, direct verify) - never a scoped tier.
        result = TierResult("full")
    if result.tier == "docs":
        own = lint_scope.own_directives(files)
        # AgentFlow's own interpreter, not `uv run`: the lane's cwd is the
        # TARGET repo's worktree, whose venv has no agentflow_loop - `uv run`
        # there crashed and the empty record read as a clean docs suite
        # (PokeAgent__91a6a1e9fa2c, 2026-11-15). sys.executable is the lane's
        # python, which carries the package wherever the tree lives.
        cmd = _cmdline(sys.executable, "-m", "agentflow_loop.lint_scope", *own)
    elif result.tier == "scaffold":
        cmd = f"{_cmdline(sys.executable)} {SCAFFOLD_CHECK}"
    else:
        cmd = result.suite or None
    return result.tier, cmd, files


TIER_MODES = ("auto", "docs", "targeted", "force-full")


def resolve_tier(requested: str, eligible: str, tier_mode=None) -> str:
    """The tier actually run for a request. Without `tier_mode` (today's
    behavior, and every repo not yet flipped to `[verify.router] mode =
    "auto"`) the requested tier is a FLOOR: the lane runs the diff's own
    eligibility only when it meets the requested tier's floor, else `full` -
    so a request stamped `full` always runs full, and a `targeted` request on
    a docs-only diff (no package suite to run) runs full too. The declared
    change-class names are accepted through class_floor - an unknown name
    floors at "full", and an unknown or incomparable `eligible` (scaffold vs
    a scoped pytest tier) resolves to "full" too (tier_meets).

    `tier_mode` (verify_router, `auto` mode only): `auto` runs exactly the
    tier the closed classifier earns; `force-full` runs full whatever the
    diff; `docs` / `targeted` keep the floor rule above. An unknown mode is
    `force-full` - doubt resolves upward."""
    if tier_mode is not None:
        mode = str(tier_mode).strip()
        if mode == "auto":
            return eligible if eligible in _TIER_RANK else "full"
        if mode not in ("docs", "targeted"):
            return "full"
    return eligible if tier_meets(eligible, class_floor(requested)) else "full"
