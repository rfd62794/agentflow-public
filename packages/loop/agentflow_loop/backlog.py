"""Find work, and dispatch the parts of it Robert has already authorised.

The problem this solves: the queue drains. Robert approves a batch, the agents work
through it, and then everything stops until he is next at a keyboard. He asked for a
system that keeps itself fed - "I will not always be available to approve."

The resolution is not to remove the approval. It is to move it. Per-item approval was
never a real decision: the decision is made when a category of work is judged worth
doing, not when the eighth instance of it is found. So `backlog_policy.yaml` holds the
approval, Robert edits that file, and this module may dispatch anything matching it and
nothing else. A finding with no matching policy entry becomes a Draft and waits.

Three limits keep an automated generator from being worse than an empty queue:

  concurrency   at most `max_open_auto_runs` auto-dispatched runs at once
  daily cap     a finder that suddenly reports 400 findings cannot spend a night on them
  breaker       N consecutive auto-dispatched failures pauses auto-dispatch entirely

The breaker is the one that matters. On 2026-09-19 ten runs died in a day, three of them
from a permission gap rather than any agent's error; a generator running that night would
have produced failures faster, not work.

Authorised entries may also carry `lane: cheap` to run that category on the cheap model
(`[dispatch] cheap_model` in agentflow.toml) instead of the default strong lane. `cheap`
is only ever for categories whose definition-of-done is a command that exits 0 -
mechanical, falsifiable work a small model can finish headless - and a cheap entry should
always set `max_files`, because the lane exists for small work and an unbounded one is a
contradiction (load_policy warns on it). Anything without `lane`, or with no
`cheap_model` configured, dispatches exactly as before.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from agentflow_board import direction, roadmap
from agentflow_loop import quality, tick_watchdog

# Finding kinds whose directives are purely additive - they may only create files.
# Used to pick the rules block in the generated directive.
ADDITIVE_KINDS = {"untested-module", "missing-readme", "missing-roadmap"}

SLUG_RE = re.compile(r"[^a-z0-9]+")


@dataclass(frozen=True)
class Finding:
    """One piece of work a finder noticed.

    `key` is the stable identity used for deduplication and must not change between
    runs for the same underlying problem - it is derived from the repo and the path,
    never from a count or a timestamp, because a key that drifts generates the same
    directive forever.

    `child` is the child-id (docs/children.json, spec C1) a path inside a child's
    territory is attributed to: the finding addresses `Repo/child-id` and its
    directive is named `Auto_<kind>-<child>-<key>.md`.
    """
    kind: str
    repo: str
    key: str
    title: str
    paths: tuple[str, ...] = ()
    detail: str = ""
    child: str | None = None

    def slug(self) -> str:
        stem = f"{self.kind}-{self.child}-{self.key}" if self.child \
            else f"{self.kind}-{self.key}"
        return SLUG_RE.sub("-", stem.lower()).strip("-")[:70]


@dataclass
class Policy:
    repos: tuple[str, ...] = ()
    authorised: tuple[dict, ...] = ()
    max_per_day: int = 12
    max_open: int = 2
    min_gap_min: int = 20
    breaker_failures: int = 3
    breaker_pause_h: int = 12
    quality: dict = field(default_factory=dict)   # the raw `quality` table: floor, coverage, checks
    warnings: tuple[str, ...] = ()                # cheap-lane entries missing max_files, etc.
    # The `subtask` row (sub-tasks spec S8): the kinds the tick may auto-approve
    # for children a parent's `## Sub-tasks` checklist declared. Absent row ->
    # () -> every spawned child waits for Robert, same as an unlisted finding.
    subtask: tuple[str, ...] = ()
    load_error: str | None = None   # set when the file failed schema validation; the
                                     # returned Policy is still the safe empty/partial one -
                                     # this field is ONLY the loud signal for doctor/pulse.

    def entry_for(self, finding: Finding) -> dict | None:
        """The policy entry authorising this finding, or None if nothing does.

        Both the kind and the repo must match. A kind authorised for one repo is not
        authorised everywhere - `broken-import` is safe in DirectiveQueueMCP and is
        deliberately not authorised in PhantomArbiter, where 105 of them are the
        symptom of a refactor that needs a human.

        A finding attributed to a child (`Repo/child-id`) is authorised only by an
        entry whose `children` list names that child, and an entry carrying
        `children` matches nothing else. An entry without `children` authorises
        repo-level findings only, exactly as before - a repo-level approval never
        silently widens to every child.
        """
        for entry in self.authorised:
            if entry.get("kind") != finding.kind:
                continue
            if finding.repo not in (entry.get("repos") or ()):
                continue
            allowed = entry.get("children")
            if finding.child:
                if not allowed or finding.child not in allowed:
                    continue
            elif allowed:
                continue
            if finding.paths and len(finding.paths) > int(entry.get("max_files", 99)):
                continue
            return entry
        return None


def load_policy(path: Path) -> Policy:
    """Read the policy. A malformed or missing file yields an EMPTY policy, which
    authorises nothing - failing closed, so a broken edit pauses auto-dispatch rather
    than widening it. Unlike before 2026-09-27, the reason is never silent: it lands in
    `Policy.load_error`, which doctor surfaces (see policy_checks in doctor.py).
    """
    from pydantic import ValidationError
    from agentflow_loop.policy_schema import PolicyDocument

    try:
        import yaml
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception as exc:
        return Policy(load_error=f"policy unreadable: {path}: {exc}")
    try:
        doc = PolicyDocument.model_validate(raw)
    except ValidationError as exc:
        first = exc.errors()[0]
        field = ".".join(str(p) for p in first["loc"])
        return Policy(load_error=f"policy invalid: {field}: {first['msg']}")

    authorised = tuple(e.model_dump(exclude_none=True) for e in doc.authorised)
    warnings = tuple(
        f"authorised entry for {e.kind!r} is lane: cheap but has no max_files"
        for e in doc.authorised if e.lane == "cheap" and not e.max_files
    )
    return Policy(
        repos=doc.repos,
        authorised=authorised,
        warnings=warnings,
        subtask=doc.subtask,
        quality=doc.quality.model_dump(),
        max_per_day=doc.budget.max_auto_dispatch_per_day,
        max_open=doc.budget.max_open_auto_runs,
        min_gap_min=doc.budget.min_minutes_between_dispatch,
        breaker_failures=doc.circuit_breaker.consecutive_failures_before_pause,
        breaker_pause_h=doc.circuit_breaker.pause_hours,
    )


# --------------------------------------------------------------------------- finders
#
# A finder takes a repo root and returns Findings. It must be cheap enough to run every
# 30 minutes, must never write anything, and must never raise - a finder that throws
# takes the whole heartbeat down with it, so `find_all` isolates each one.


def _children(root: Path) -> tuple:
    """The children a repo declares in docs/children.json (spec C2, M6.1).
    () when the file is absent or malformed - and () while the board package has
    no `children` module at all, so a repo with no index behaves as today."""
    try:
        from agentflow_board import children
    except ImportError:
        return ()
    try:
        return tuple(children.load(root))
    except Exception:                                     # noqa: BLE001 - a finder never raises
        return ()


def _child_for(rel: str, kids, log=None) -> str | None:
    """The child-id whose `path` or `docs_path` contains `rel`, or None when the
    path is repo-level. A path inside two children is an error in the repo's
    index: it is logged and left unattributed, never silently guessed."""
    hits = set()
    for c in kids:
        bases = [str(getattr(c, "path", "") or "")]
        if getattr(c, "docs_path", None):
            bases.append(str(c.docs_path))
        for base in bases:
            base = base.rstrip("/").rstrip("\\")
            if base and (rel == base or rel.startswith(base + "/")):
                hits.add(c.id)
                break
    if len(hits) > 1:
        if log:
            log(f"backlog: {rel} is inside multiple children "
                f"({', '.join(sorted(hits))}) - left unattributed")
        return None
    return next(iter(hits), None)


SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build",
             ".worktrees", ".devin-scratch", "public", "public-games", ".superpowers",
             # Code we have already decided not to maintain. Generating work against
             # retired code is the most expensive kind of noise, because every finding
             # looks legitimate in isolation.
             "archive", "archived", "retired", "legacy", "vendor", "third_party",
             "migrations", "fixtures", "examples", "scratch",
             # Staging areas: copies taken in to be looked at, not code we maintain.
             # Work generated against these lands in a directory that may vanish.
             "tmp", "intake", "extracted", "_check", "_scratch"}


def _has_local_convention(path: Path, siblings: list[Path], satisfied) -> bool:
    """Does the code around `path` establish that what it is missing is a gap?

    This rule is why the generator is usable at all. A first cut of `untested-module`
    reported 730 findings in RFDGameStudio - but that number is not 730 tasks, it is
    ONE fact: that repo does not unit-test game content, which is Robert's decision and
    not a backlog. Reporting a category-wide convention as N individual tasks would let
    the generator spend two months on work nobody chose.

    So a missing thing only counts when its neighbours have it. If no sibling is tested,
    the absence is a choice; if siblings are tested, this module was missed.
    """
    return any(satisfied(s) for s in siblings if s != path)


class ScanBudgetExceeded(Exception):
    """A finder ran past the scan deadline find_all set for its repo."""


#: Wall-clock share of ONE repo's finders inside the tick (the whole scan has
#: its own `budget_s`). On 2026-12-04 `find_untested_modules` spent 5+ minutes in
#: one repo (ExampleMCP) with no heartbeat.
REPO_SCAN_BUDGET_S = 300.0

#: ONE finder's share inside the repo's: a finder that overruns is cut and the
#: repo's later finders still get their turn (a repo that keeps overrunning in
#: find_untested_modules must not lose its todo/readme/roadmap findings).
FINDER_SCAN_BUDGET_S = 40.0

#: Files between two budget checks / heartbeats while a finder walks a tree.
SCAN_CHECK_EVERY = 200

_scan = threading.local()          # the active deadline (per thread), set by find_all


def _scan_check(*, beat: bool = False) -> None:
    """Raise ScanBudgetExceeded past the active deadline; optionally beat for the
    tick's hang watchdog. A no-op outside find_all (manual sweeps are unbounded)."""
    if beat:
        tick_watchdog.note_step("backlog scan")
    deadline = getattr(_scan, "deadline", None)
    if deadline is not None and getattr(_scan, "clock", time.monotonic)() >= deadline:
        raise ScanBudgetExceeded


def _walk(root: Path, suffixes: tuple[str, ...]):
    # SKIP_DIRS are pruned while walking, below root only: matching the absolute
    # parts included root's own ancestors, so a repo anywhere under a folder named
    # like a skip dir (a dispatch worktree under .worktrees\, a checkout under /tmp
    # or build/) was walked as empty and every finder reported nothing. Pruning
    # (rather than rglob + filter) also never descends into .git, node_modules,
    # .venv or .worktrees at all - rglob read every one of their entries first.
    seen = 0
    for dirpath, dirnames, filenames in os.walk(root):
        # sorted: os.walk order differs from rglob's, and which finding is reported
        # first (the dedup/priority key's tie-break) must be stable between passes
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for name in sorted(filenames):
            seen += 1
            if seen % SCAN_CHECK_EVERY == 0:
                _scan_check(beat=True)
            if os.path.splitext(name)[1] in suffixes:
                yield Path(dirpath) / name


def find_untested_modules(root: Path, repo: str, *, children=None,
                          log=None) -> list[Finding]:
    """Source modules with no test file anywhere that mentions them.

    Deliberately loose: it matches on the module name appearing in any test file, not
    on a naming convention, because this repo tests by behaviour rather than by mirror
    file. A loose check under-reports, which is the right direction for something that
    generates work automatically.
    """
    kids = _children(root) if children is None else children
    tests = []
    for path in _walk(root, (".py", ".ts", ".tsx")):
        if "test" in path.name.lower() or "test" in {p.lower() for p in path.relative_to(root).parts}:
            try:
                tests.append(path.read_text(encoding="utf-8", errors="ignore"))
            except OSError:
                continue
    blob = "\n".join(tests)
    if not blob:
        return []                 # a repo with no tests at all is a decision, not a backlog

    seen_stems: dict[str, bool] = {}

    def tested(path: Path) -> bool:
        stem = path.stem
        if stem not in seen_stems:               # a substring scan of the whole test blob
            seen_stems[stem] = stem in blob
        return seen_stems[stem]

    candidates = []
    for path in _walk(root, (".py", ".ts")):
        # .tsx is excluded on purpose. The studio's architecture keeps logic out of the
        # view layer - Dissonance computes nothing in TS - so a test on a presentational
        # component asserts that React renders, which is neither true progress nor worth
        # a directive. Logic modules are where a test earns its keep.
        name = path.stem
        if name.startswith((".", "_")) or "test" in name.lower():
            continue
        if "components" in path.relative_to(root).parts or name[:1].isupper():
            continue              # a component by folder or by PascalCase filename
        if name in {"index", "types", "setup", "conftest", "__init__", "main"}:
            continue
        if name.endswith((".types", ".data", ".config", ".d")):
            continue              # declarations and data tables, not behaviour
        try:
            if len(path.read_text(encoding="utf-8", errors="ignore").splitlines()) < 40:
                continue          # too small to be worth a test file of its own
        except OSError:
            continue
        candidates.append(path)

    by_folder: dict[Path, list[Path]] = {}
    for path in candidates:
        by_folder.setdefault(path.parent, []).append(path)

    out = []
    for n, path in enumerate(candidates):
        if n % 25 == 0:
            _scan_check(beat=True)
        if tested(path):
            continue
        if not _has_local_convention(path, by_folder[path.parent], tested):
            continue              # nothing in this folder is tested: a choice, not a gap
        rel = path.relative_to(root).as_posix()
        out.append(Finding("untested-module", repo, rel,
                           f"{rel} has no tests while its neighbours do", (rel,),
                           child=_child_for(rel, kids, log)))
    return out


# The marker must open a real comment: at the start of the line, or after code. A first
# cut omitted the leading guard and matched this module's own docstring explaining the
# rule - a finder that reads prose about TODOs as a TODO generates work out of nothing.
TODO_RE = re.compile(r"""(?:^|[^"'`\w])(?:#|//)\s*(TODO|FIXME)\b[:(]?\s*(.{10,160})""")


def find_todo_markers(root: Path, repo: str, *, children=None,
                      log=None) -> list[Finding]:
    """TODO and FIXME markers that name a concrete action.

    A marker we wrote is work we already decided to do. Markers shorter than ten
    characters are skipped because "# TODO" alone carries no task, and the generated
    directive tells the agent to report back rather than guess when the marker turns
    out to be a design question.
    """
    kids = _children(root) if children is None else children
    out = []
    for path in _walk(root, (".py", ".ts", ".tsx", ".lua")):
        try:
            lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        for number, line in enumerate(lines, 1):
            match = TODO_RE.search(line)
            if not match:
                continue
            rel = path.relative_to(root).as_posix()
            text = match.group(2).strip().rstrip("*/").strip()
            out.append(Finding("todo-marker", repo, f"{rel}:{number}",
                               f"{match.group(1)} in {rel}:{number} - {text[:80]}",
                               (rel,), detail=text, child=_child_for(rel, kids, log)))
    return out


def find_missing_readme(root: Path, repo: str, *, children=None,
                        log=None) -> list[Finding]:
    """Packages with code but no README."""
    kids = _children(root) if children is None else children

    def documented(folder: Path) -> bool:
        return any((folder / n).exists() for n in ("README.md", "readme.md", "README.rst"))

    folders = []
    for marker in ("__init__.py", "package.json"):
        for path in _walk(root, (Path(marker).suffix,)):
            if path.name != marker or path.parent == root:
                continue
            folder = path.parent
            if len([p for p in folder.glob("*") if p.suffix in (".py", ".ts", ".tsx")]) < 3:
                continue          # too small to need its own README
            folders.append(folder)

    out = []
    for folder in folders:
        if documented(folder):
            continue
        peers = [f for f in folders if f.parent == folder.parent]
        if not _has_local_convention(folder, peers, documented):
            continue              # no peer is documented either: a convention, not a gap
        rel = folder.relative_to(root).as_posix()
        out.append(Finding("missing-readme", repo, rel,
                           f"{rel} has no README while its peers do", (f"{rel}/README.md",),
                           child=_child_for(rel, kids, log)))
    return out


def find_missing_roadmap(root: Path, repo: str) -> list[Finding]:
    """Repos with no usable `docs/ROADMAP.md` for the swarm to propel against.

    One finding per repo and no convention check: unlike tests or READMEs this is
    not a per-folder gap weighed against its neighbours - the roadmap is the one
    document a whole repo either has or is waiting on. `docs/DIRECTION.md` joins
    `paths` when it is missing too, because the same run drafts both.

    A prose-only ROADMAP.md still counts as missing: five repos had prose and no
    `yaml roadmap` block, which is the part the swarm reads. A file with a valid
    block is a roadmap even when it is `stale` - re-planning it is propulsion's
    job, not this finder's.
    """
    try:
        docs = root / "docs"
        paths = ("docs/ROADMAP.md",)
        if not (docs / "DIRECTION.md").exists():
            paths += ("docs/DIRECTION.md",)
        if not (docs / "ROADMAP.md").exists():
            return [Finding("missing-roadmap", repo, "roadmap",
                            f"{repo} has no roadmap", paths)]
        rm = roadmap.load(root)
        if rm is not None and not rm.errors:
            return []
        return [Finding("missing-roadmap", repo, "roadmap",
                        f"{repo} has a prose roadmap with no roadmap block", paths,
                        detail="ROADMAP.md exists but has no valid `yaml roadmap` block - "
                               "keep the prose, add the block")]
    except OSError:
        return []                       # unreadable roots are skipped, not fatal


def find_missing_direction(root: Path, repo: str) -> list[Finding]:
    """Repos whose direction interview is unfinished - or never happened.

    One finding per repo, like missing-roadmap, and it outranks it: the six
    answers are the intent layer a roadmap (and every other finding) drafts
    against, so an uninterviewed repo is the swarm guessing at purpose. A
    missing DIRECTION.md, a prose-only file, and a block with errors all count
    as zero answers; a partial block reports how many of the six are answered.

    A skip answer stores the field empty (direction.answer coerces it) - the
    only record that a human went through and declined every question is the
    `answered` stamp on an otherwise empty block, so that one case stays
    silent instead of re-filing the interview forever.
    """
    try:
        d = direction.load(root)
        if d is not None and not d.errors:
            left = direction.unanswered(d)
            if not left:
                return []                       # all six answered
            if d.answered and len(left) == len(direction.QUESTIONS):
                return []                       # interviewed; every question skipped
            answered = len(direction.QUESTIONS) - len(left)
        else:
            answered = 0                        # no file, no block, or an invalid one
        return [Finding("missing-direction", repo, "direction",
                        f"{repo}: {answered} of {len(direction.QUESTIONS)} "
                        "direction questions answered",
                        ("docs/DIRECTION.md",))]
    except Exception:                                     # noqa: BLE001 - a finder never raises
        return []


# ----------------------------------------------------------- the quality floor
#
# These finders read the policy's `quality` table (per-repo suite and coverage
# commands, the coverage targets and `measure_every_days`) and the measurements
# quality.py caches under the state dir. They stay cheap: a fresh cache entry is
# a file read, and only a stale one spends a suite run - and even that is skipped
# on a dirty checkout, which is not the repo's state.

QUALITY_KINDS = ("failing-test", "skipped-test", "coverage-below-target")

#: Every kind whose work is writing or fixing tests verifies with the repo's own
#: declared suite command - the quality floor's three plus untested-module, which
#: used to fall back to a bare `python -m pytest` and die probing interpreters in
#: repos where that interpreter does not exist (2026-09-22).
SUITE_CHECKED_KINDS = QUALITY_KINDS + ("untested-module",)


def _quality_check(policy: Policy | None, repo: str, kind: str) -> str | None:
    checks = ((policy.quality if policy else {}) or {}).get("checks") or {}
    return (checks.get(repo) or {}).get(kind)


def _floor(policy: Policy | None, name: str) -> int:
    floor = ((policy.quality if policy else {}) or {}).get("floor") or {}
    try:
        return int(floor.get(name, 0))
    except (TypeError, ValueError):
        return 0


def _suite_counts(root: Path, repo: str, policy: Policy | None, state_dir: Path | None,
                  seams, now: datetime | None,
                  inline: bool = True) -> tuple[dict, str] | None:
    """(counts, output) for the repo's suite, or None when nothing was measured."""
    command = _quality_check(policy, repo, "suite")
    entry = quality.measure(root, repo, "suite", command, quality.SUITE_MAX_AGE,
                            state_dir, seams or quality.default_seams(),
                            now or datetime.now(), inline=inline)
    if not entry:
        return None
    output = entry.get("output", "")
    return quality.parse(output), output


def find_failing_tests(root: Path, repo: str, *, policy: Policy | None = None,
                       state_dir: Path | None = None, seams=None,
                       now: datetime | None = None,
                       inline: bool = True) -> list[Finding]:
    """A suite reporting failures or errors is one finding - the floor is 0."""
    try:
        measured = _suite_counts(root, repo, policy, state_dir, seams, now, inline)
        if not measured:
            return []
        counts, output = measured
        n = (counts["failed"] or 0) + (counts["errors"] or 0)
        if n <= _floor(policy, "failed"):
            return []
        return [Finding("failing-test", repo, "suite",
                        f"{repo}: {n} failing test(s)",
                        detail=quality.tail(output, 30))]
    except Exception:                                     # noqa: BLE001 - a finder never raises
        return []


def find_skipped_tests(root: Path, repo: str, *, policy: Policy | None = None,
                       state_dir: Path | None = None, seams=None,
                       now: datetime | None = None,
                       inline: bool = True) -> list[Finding]:
    """A suite reporting skips is one finding - a skipped test is a defect, not a state."""
    try:
        measured = _suite_counts(root, repo, policy, state_dir, seams, now, inline)
        if not measured:
            return []
        counts, output = measured
        n = counts["skipped"] or 0
        if n <= _floor(policy, "skipped"):
            return []
        return [Finding("skipped-test", repo, "skips",
                        f"{repo}: {n} skipped test(s)",
                        detail=quality.tail(output, 30))]
    except Exception:                                     # noqa: BLE001 - a finder never raises
        return []


def _coverage_report(root: Path) -> tuple[float, dict[str, float]] | None:
    """(total percent, per-file percents) out of the coverage.py JSON report."""
    try:
        raw = json.loads((root / ".coverage.json").read_text(encoding="utf-8"))
        total = float(raw["totals"]["percent_covered"])
        files = {path: float(f["summary"]["percent_covered"])
                 for path, f in (raw.get("files") or {}).items()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    return total, files


def _test_path_for(root: Path, module: str) -> str:
    """The test file a module maps to: an existing test_<stem>/<stem>.test file by
    name, else the tests_<x> sibling of an agentflow_<x> package, else the bare
    test-file name as a hint."""
    stem = Path(module).stem
    for path in _walk(root, (".py", ".ts")):
        if path.stem in (f"test_{stem}", f"{stem}.test"):
            return path.relative_to(root).as_posix()
    parts = module.split("/")
    if len(parts) > 1 and parts[-2].startswith("agentflow_"):
        tests = f"tests_{parts[-2].removeprefix('agentflow_')}"
        return "/".join(parts[:-2] + [tests, f"test_{stem}.py"])
    return f"test_{stem}{Path(module).suffix or '.py'}"


def find_coverage_gaps(root: Path, repo: str, *, policy: Policy | None = None,
                       state_dir: Path | None = None, seams=None,
                       now: datetime | None = None, children=None,
                       log=None, inline: bool = True) -> list[Finding]:
    """A repo below its coverage target is one finding naming its worst module."""
    try:
        kids = _children(root) if children is None else children
        table = (policy.quality if policy else {}) or {}
        targets = table.get("coverage") or {}
        target = targets.get(repo, targets.get("default"))
        command = _quality_check(policy, repo, "coverage")
        if target is None or not command:
            return []
        days = int(table.get("measure_every_days") or quality.DEFAULT_MEASURE_EVERY_DAYS)
        entry = quality.measure(root, repo, "coverage", command, timedelta(days=days),
                                state_dir, seams or quality.default_seams(),
                                now or datetime.now(), inline=inline)
        if not entry:
            return []
        report = _coverage_report(root)
        if report is None:
            return []
        total, files = report
        if total >= float(target):
            return []
        worst = min(files, key=files.get) if files else ""
        title = (f"{repo}: coverage {total:.1f}% is below the {int(target)}% target"
                 + (f"; least covered: {worst} ({files[worst]:.1f}%)" if worst else ""))
        return [Finding("coverage-below-target", repo, worst or "coverage", title,
                        (_test_path_for(root, worst),) if worst else (),
                        child=_child_for(worst, kids, log) if worst else None)]
    except Exception:                                     # noqa: BLE001 - a finder never raises
        return []


def find_xdist_absent(root: Path, repo: str) -> list[Finding]:
    """A decided calibration record saying `pytest-xdist not declared` is a
    normal-PR backlog item: add it to the repo's dev group. AgentFlow never
    edits target dependencies itself. Once the repo declares xdist the record
    is outgrown (the next verify re-queues calibration), so nothing is found."""
    try:
        from agentflow_loop import config as loop_config, verify_xdist, xdist_calibration
        rec = xdist_calibration.load(
            getattr(loop_config.load(), "state_dir", None), repo)
        if not rec or rec.get("enabled") \
                or rec.get("reason") != verify_xdist.NOT_DECLARED \
                or verify_xdist.has_xdist(root):
            return []
        detail = ("calibration cannot run without it; add it through a "
                  "normal PR, and keep -p xdist explicit in addopts if the "
                  "laptop's plugin autoload is off")
        if rec.get("recommendation"):
            detail = f"{rec['recommendation'].rstrip('.')} - {detail}"
        return [Finding(
            "xdist-absent", repo, "pyproject",
            f"Add pytest-xdist to {repo}'s dev group so verify can run its "
            "suite in parallel", ("pyproject.toml",), detail)]
    except Exception:                                     # noqa: BLE001 - a finder never raises
        return []


def _quality_jobs(policy: Policy | None, repo: str) -> list[tuple[str, str, timedelta]]:
    """The (kind, command, max_age) measurements the quality finders ask of one
    repo: its suite (at most once a day) and, with a coverage target and
    command, its coverage run (every `measure_every_days`)."""
    jobs: list[tuple[str, str, timedelta]] = []
    suite = _quality_check(policy, repo, "suite")
    if suite:
        jobs.append(("suite", suite, quality.SUITE_MAX_AGE))
    table = (policy.quality if policy else {}) or {}
    targets = table.get("coverage") or {}
    command = _quality_check(policy, repo, "coverage")
    if command and targets.get(repo, targets.get("default")) is not None:
        try:
            days = int(table.get("measure_every_days") or quality.DEFAULT_MEASURE_EVERY_DAYS)
        except (TypeError, ValueError):
            days = quality.DEFAULT_MEASURE_EVERY_DAYS
        jobs.append(("coverage", command, timedelta(days=days)))
    return jobs


def stale_quality_jobs(workspace: Path, policy: Policy, state_dir: Path | None,
                       now: datetime) -> list[tuple[str, str, str, timedelta]]:
    """(repo, kind, command, max_age) for every policy repo measurement whose
    cache entry is missing or stale - cheap: one read of quality.json."""
    out = []
    for repo in policy.repos:
        if not (workspace / repo).is_dir():
            continue
        for kind, command, max_age in _quality_jobs(policy, repo):
            if quality.is_stale(repo, kind, command, max_age, state_dir, now) \
                    and not quality.skip_recent(state_dir, repo, kind, now):
                out.append((repo, kind, command, max_age))
    return out


def quality_status(workspace: Path, policy: Policy, state_dir: Path | None,
                   now: datetime) -> dict:
    """What the quality cache looks like right now, for the tick's log line and
    the doctor row: `stale` = [(repo, kind, age_s)] measured but past max_age,
    `never` = [(repo, kind, skip_reason_or_"")] with no entry at all,
    `backed_off` = the (repo, kind)s inside the skip backoff. Reads two files."""
    out = {"stale": [], "never": [], "backed_off": []}
    if state_dir is None:
        return out
    data = quality._load(state_dir)
    for repo in policy.repos:
        if not (workspace / repo).is_dir():
            continue
        for kind, command, max_age in _quality_jobs(policy, repo):
            if not quality.is_stale(repo, kind, command, max_age, state_dir, now):
                continue
            reason = quality.skip_recent(state_dir, repo, kind, now)
            if reason:
                out["backed_off"].append((repo, kind))
            entry = (data.get(repo) or {}).get(kind) or {}
            try:
                age = (now - datetime.fromisoformat(str(entry.get("at")))).total_seconds()
            except (TypeError, ValueError):
                out["never"].append((repo, kind, reason or ""))
                continue
            out["stale"].append((repo, kind, age))
    return out


def measure_quality(workspace: Path, policy: Policy, state_dir: Path, *, seams=None,
                    log=None, slot_timeout_s: float = 600.0, now_fn=datetime.now,
                    slot=None) -> dict:
    """The detached worker's pass (`agentflow backlog measure`): refresh every
    stale measurement, each suite run inside the machine-wide heavy-test slot.

    The wait for the slot is bounded (`slot_timeout_s`); when it runs out the
    pass stops, names what it left, and the next tick's spawn retries - the
    suite never runs beside a saturated slot and nothing waits unboundedly."""
    from agentflow_loop import heavy_test_slot
    log = log or (lambda line: None)
    slot = slot or heavy_test_slot.slot
    base = seams or quality.default_seams()
    out = {"measured": [], "skipped": [], "deferred": []}
    jobs = stale_quality_jobs(workspace, policy, state_dir, now_fn())
    for n, (repo, kind, command, max_age) in enumerate(jobs):
        def run_in_slot(cmd, cwd, timeout, _repo=repo, _kind=kind):
            with slot(f"quality {_kind} {_repo}", state_dir=state_dir,
                      timeout_s=slot_timeout_s, log=log):
                return base.run(cmd, cwd, timeout)
        job_seams = SimpleNamespace(git=base.git, run=run_in_slot)
        try:
            entry = quality.measure(workspace / repo, repo, kind, command, max_age,
                                    state_dir, job_seams, now_fn())
        except heavy_test_slot.HeavySlotTimeout as exc:
            out["deferred"] = [f"{r}/{k}" for r, k, _c, _a in jobs[n:]]
            log(f"quality: no heavy-test slot for {repo} {kind}; deferring "
                f"{len(out['deferred'])} measurement(s) to a later pass: {exc}")
            break
        except Exception as exc:                                     # noqa: BLE001
            out["skipped"].append(f"{repo}/{kind}")
            log(f"quality: {repo} {kind} measurement failed: {exc}")
            continue
        (out["measured"] if entry else out["skipped"]).append(f"{repo}/{kind}")
    return out


FINDERS = (find_missing_direction, find_untested_modules, find_todo_markers,
           find_missing_readme, find_missing_roadmap,
           find_failing_tests, find_skipped_tests, find_coverage_gaps,
           find_xdist_absent)

#: The finders that take the extra `policy`/`state_dir`/`seams`/`now` arguments -
#: the quality floor's, which measure through the state-dir cache.
_QUALITY_FINDERS = (find_failing_tests, find_skipped_tests, find_coverage_gaps)

#: The finders that walk source paths and therefore attribute each finding to a
#: child (docs/children.json) when it declares one.
_PATH_FINDERS = (find_untested_modules, find_todo_markers, find_missing_readme,
                 find_coverage_gaps)


def find_all(workspace: Path, policy: Policy, *, log=None, state_dir: Path | None = None,
             seams=None, now: datetime | None = None, inline: bool = True,
             budget_s: float | None = None, clock=time.monotonic) -> list[Finding]:
    """Run every finder over every policy repo, isolating failures.

    One finder raising must not stop the others: a generator that goes silent because a
    single regex hit a surprising file is the failure mode this whole system exists to
    remove. A repo's children.json is read once per repo and handed to the path
    finders.

    `inline=False` is the tick's mode: the quality finders read their cached
    measurements and never run a suite (see quality.py). Each repo is a beat
    for the tick's hang watchdog, and `budget_s` (None = unbounded) is the
    scan's own wall-clock share: past it the remaining repos are skipped with
    one log line and the next pass scans them again.
    """
    out: list[Finding] = []
    t0 = clock()
    _scan.clock = clock
    try:
        for repo in policy.repos:
            root = workspace / repo
            if not root.is_dir():
                continue
            if budget_s is not None and clock() - t0 >= budget_s:
                if log:
                    log(f"backlog: scan budget {int(budget_s)}s spent before {repo}; "
                        "remaining repos wait for the next pass")
                break
            tick_watchdog.note_step(f"backlog scan {repo}")
            repo_t0 = clock()
            repo_deadline = repo_t0 + REPO_SCAN_BUDGET_S
            kids = _children(root)
            for finder in FINDERS:
                _scan.deadline = min(repo_deadline, clock() + FINDER_SCAN_BUDGET_S)
                try:
                    kwargs = {}
                    if finder in _QUALITY_FINDERS:
                        kwargs.update(policy=policy, state_dir=state_dir,
                                      seams=seams, now=now, inline=inline)
                    if finder in _PATH_FINDERS:
                        kwargs.update(children=kids, log=log)
                    out.extend(finder(root, repo, **kwargs))
                except ScanBudgetExceeded:
                    if log:
                        log(f"backlog: {finder.__name__} in {repo} hit its scan budget "
                            f"({int(FINDER_SCAN_BUDGET_S)}s per finder, "
                            f"{int(REPO_SCAN_BUDGET_S)}s per repo); its findings wait "
                            "for the next pass")
                    continue
                except Exception as exc:                      # noqa: BLE001 - isolation is the point
                    if log:
                        log(f"backlog: {finder.__name__} failed in {repo}: {exc}")
    finally:
        _scan.deadline = None
    return out


# ----------------------------------------------------------------------------- state


@dataclass
class BacklogState:
    """Rate and breaker state. Deliberately NOT the dedup store.

    Deduplication is done by looking for the directive file the generator would create,
    because a directive on disk survives this file being deleted, the state being reset,
    or the generator being rewritten. State that can be lost must not be the only thing
    standing between a finding and a duplicate directive.
    """
    dispatched: list = field(default_factory=list)   # [{"key", "at", "repo", "file"}]
    failures: int = 0
    paused_until: str = ""

    @classmethod
    def load(cls, path: Path) -> "BacklogState":
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return cls()
        return cls(dispatched=raw.get("dispatched") or [], failures=int(raw.get("failures", 0)),
                   paused_until=raw.get("paused_until", ""))

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"dispatched": self.dispatched[-200:], "failures": self.failures,
                                    "paused_until": self.paused_until}, indent=1), encoding="utf-8")

    def today(self, now: datetime) -> int:
        stamp = now.strftime("%Y-%m-%d")
        return sum(1 for d in self.dispatched if str(d.get("at", "")).startswith(stamp))

    def last_at(self) -> datetime | None:
        for entry in reversed(self.dispatched):
            try:
                return datetime.fromisoformat(entry["at"])
            except (KeyError, ValueError):
                continue
        return None

    def paused(self, now: datetime) -> bool:
        if not self.paused_until:
            return False
        try:
            return now < datetime.fromisoformat(self.paused_until)
        except ValueError:
            return False

    def record_failure(self, now: datetime, policy: Policy) -> bool:
        """Count a failure; return True if this one tripped the breaker."""
        self.failures += 1
        if self.failures >= policy.breaker_failures:
            self.paused_until = (now + timedelta(hours=policy.breaker_pause_h)).isoformat(timespec="seconds")
            return True
        return False

    def record_success(self) -> None:
        self.failures = 0


def blocked_reason(state: BacklogState, policy: Policy, now: datetime, open_runs: int) -> str:
    """Why auto-dispatch may not happen right now, or "" if it may."""
    if not policy.authorised:
        return "policy authorises nothing (missing or malformed backlog_policy.yaml)"
    if state.paused(now):
        return f"circuit breaker open until {state.paused_until} after {state.failures} failures"
    if open_runs >= policy.max_open:
        return f"{open_runs} auto runs already open (max {policy.max_open})"
    if state.today(now) >= policy.max_per_day:
        return f"daily cap reached ({policy.max_per_day})"
    last = state.last_at()
    if last and now - last < timedelta(minutes=policy.min_gap_min):
        return f"last dispatch was {int((now - last).total_seconds() // 60)} min ago"
    return ""


# ------------------------------------------------------------------------- generating


def directive_path(workspace: Path, finding: Finding) -> Path:
    """Where this finding's directive lives, if it has one.

    The filename encodes the finding key, which makes the FILE the deduplication store.
    A JSON index would work until the day it is deleted, reset, or outlived by a rewrite
    - and then every directive ever generated would be generated again. A file on disk
    cannot drift out of sync with whether the directive exists.
    """
    return workspace / finding.repo / "docs" / "directives" / f"Auto_{finding.slug()}.md"


def already_handled(workspace: Path, finding: Finding) -> bool:
    if directive_path(workspace, finding).exists():
        return True
    if finding.kind != "missing-direction":
        return False
    from agentflow_loop import direction_closure
    return bool(direction_closure.open_rows(workspace / finding.repo))


#: Kinds whose directive asks a human rather than an agent. They are written
#: assigned to `robert` and WITHOUT the `| Policy |` row - that row is the one
#: thing that lets backlog-policy move Queued -> Approved itself, so omitting
#: it is what makes the finding unapprovable by the policy actor.
HUMAN_ONLY_KINDS = {"missing-direction"}


def write_directive(workspace: Path, finding: Finding, entry: dict, now: datetime,
                    *, check: str | None = None, suite: str | None = None) -> Path:
    """Create the directive, Queued, carrying the Policy row that authorises it.

    `suite` is the repo's own test command from the policy's quality table - the
    missing-roadmap body names it so `test` exit/accept entries use the real one.
    """
    from . import directive_text

    try:
        from directive_queue_mcp import queue_block as qb
    except ImportError as exc:                      # the queue is not importable here
        raise RuntimeError(f"queue unavailable: {exc}") from None

    path = directive_path(workspace, finding)
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = now.strftime("%Y-%m-%d %H:%M")
    human = finding.kind in HUMAN_ONLY_KINDS
    why = (f"generated from a {finding.kind} finding; asks the repo's owner - "
           "never auto-approved or dispatched" if human else
           f"generated from a {finding.kind} finding authorised in backlog_policy.yaml"
           # The lane the policy entry names, recorded at generation; dispatch
           # re-resolves it against the live policy file before choosing a model.
           + ("; lane=cheap" if entry.get("lane") == "cheap" else ""))
    block = qb.render(qb.QueueState(
        "Queued", "robert" if human else "devin", None, None,
        (f"{stamp} · {qb.POLICY_ACTOR} · none → Queued — {why}",),
        None if human else finding.kind,
    ))
    answers = (direction.load(workspace / finding.repo)
               if finding.kind == "missing-roadmap" else None)
    path.write_text(directive_text.build(finding, entry, check=check, suite=suite,
                                         direction=answers) + "\n"
                    + block + "\n", encoding="utf-8")
    return path


def generate(workspace: Path, policy: Policy, state: BacklogState, now: datetime,
             *, approve, open_runs: int = 0, log=None,
             state_dir: Path | None = None, seams=None, inline: bool = True,
             scan_budget_s: float | None = None) -> dict:
    """One pass: find work, and dispatch the first authorised finding that fits.

    Deliberately dispatches AT MOST ONE per tick. The heartbeat runs every 30 minutes,
    so one per tick is more throughput than this queue has ever sustained, and a bug that
    generates bad directives produces one of them before the next tick can be stopped
    rather than a dozen.
    """
    out = {"found": 0, "auto": 0, "dispatched": None, "skipped": ""}

    for warning in policy.warnings:
        if log:
            log(f"backlog: policy: {warning}")

    findings = find_all(workspace, policy, log=log, state_dir=state_dir, seams=seams, now=now,
                        inline=inline, budget_s=scan_budget_s)
    out["found"] = len(findings)
    eligible = [f for f in findings if policy.entry_for(f) and not already_handled(workspace, f)]
    out["auto"] = len(eligible)

    reason = blocked_reason(state, policy, now, open_runs)
    if reason:
        out["skipped"] = reason
        return out
    if not eligible:
        out["skipped"] = "nothing authorised and unhandled"
        return out

    # Policy order is priority order: entry_for walks `authorised` top-down, so sorting
    # by the index of the matching entry makes the file itself the priority list. The
    # index is the ENTRY's, not the kind's - a kind can appear twice now, once for the
    # repo and once scoped to a `children` list.
    index = {id(e): i for i, e in enumerate(policy.authorised)}
    finding = min(eligible, key=lambda f: (index.get(id(policy.entry_for(f)), 99), f.key))
    entry = policy.entry_for(finding)

    # A test-writing finding's verification is the repo's own suite command from
    # the policy - the generated directive carries it as its check.
    check = (_quality_check(policy, finding.repo, "suite")
             if finding.kind in SUITE_CHECKED_KINDS else None)
    try:
        path = write_directive(workspace, finding, entry, now, check=check,
                               suite=_quality_check(policy, finding.repo, "suite"))
    except (OSError, RuntimeError) as exc:
        out["skipped"] = f"could not write directive: {exc}"
        return out

    result = approve(finding.repo, path.name)
    if "error" in result:
        # Leave the file in place, Queued. It is a valid directive Robert can approve by
        # hand, and deleting it would make the same finding regenerate next tick.
        out["skipped"] = f"approve failed: {result['error']}"
        if log:
            log(f"backlog: approve {finding.repo}/{path.name}: {result['error']}")
        return out

    state.dispatched.append({"key": finding.key, "kind": finding.kind, "repo": finding.repo,
                             "file": path.name, "at": now.isoformat(timespec="seconds")})
    out["dispatched"] = f"{finding.repo}/{path.name}"
    return out


# ------------------------------------------------------------------ one-shot sweep
#
# `generate` drips one authorised finding per tick behind the daily cap. A sweep is
# the manual bulk pass (`agentflow backlog sweep --kind missing-roadmap`): it runs
# one finder over every policy repo and writes every finding as a Queued directive,
# for a human to approve by hand - the queue's dispatcher only ever starts work a
# human or the policy approved, so a bulk write stays Queued, never Approved.

#: Kind -> the finder that emits it. The quality finders measure through the
#: state-dir cache like `find_all` does; the rest are pure reads.
_SWEEP_FINDERS = {
    "untested-module": find_untested_modules,
    "todo-marker": find_todo_markers,
    "missing-readme": find_missing_readme,
    "missing-direction": find_missing_direction,
    "missing-roadmap": find_missing_roadmap,
    "failing-test": find_failing_tests,
    "skipped-test": find_skipped_tests,
    "coverage-below-target": find_coverage_gaps,
}


def _has_open_directive(root: Path, kind: str) -> bool:
    """True when the repo's docs/directives already holds an OPEN directive carrying
    this kind's `| Policy |` row. Done and Superseded do not count as open - but a
    closed sweep file still blocks below through `already_handled`, because the
    file itself is the dedup store and must not be rewritten."""
    from directive_queue_mcp import queue_block as qb
    from directive_queue_mcp import scanner
    for path in scanner.discover_directive_files(root):
        try:
            block = qb.parse(path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        if block is not None and block.policy == kind \
                and block.status not in ("Done", "Superseded"):
            return True
    return False


def sweep(workspace: Path, policy: Policy, kind: str, now: datetime, *,
          dry_run: bool = False, state_dir: Path | None = None, seams=None) -> dict:
    """Run `kind`'s finder over every policy repo and write one Queued directive per
    finding - ignoring the daily cap and the authorised-order priority.

    Returns {"found", "written", "skipped"}; on an unknown kind, {"error"}. Repos
    with an open directive of the kind - or with the file the finding would write -
    are skipped, so a second sweep is a no-op.
    """
    finder = _SWEEP_FINDERS.get(kind)
    if finder is None:
        return {"error": f"unknown kind {kind!r} - one of {', '.join(sorted(_SWEEP_FINDERS))}"}
    out = {"found": 0, "written": [], "skipped": []}
    # A sweep is scoped by the kind's own `repos`, not by the policy's whole repo list:
    # `missing-roadmap` deliberately leaves out repos being archived, and a sweep that
    # ignored that wrote directives into DevinCLIMCP and DirectiveQueueMCP (2026-09-22).
    scoped = tuple(
        repo for entry in policy.authorised if entry.get("kind") == kind
        for repo in (entry.get("repos") or ())
    )
    for repo in (scoped or policy.repos):
        root = workspace / repo
        if not root.is_dir():
            continue
        try:
            if finder in _QUALITY_FINDERS:
                findings = finder(root, repo, policy=policy, state_dir=state_dir,
                                  seams=seams, now=now)
            else:
                findings = finder(root, repo)
        except Exception:                                    # noqa: BLE001
            continue
        out["found"] += len(findings)
        if not findings:
            continue
        if _has_open_directive(root, kind) \
                or any(already_handled(workspace, f) for f in findings):
            out["skipped"].append(f"{repo}: already has an open {kind} directive")
            continue
        for finding in findings:
            entry = policy.entry_for(finding) or {"why": f"one-shot sweep of {kind}"}
            check = (_quality_check(policy, repo, "suite")
                     if kind in QUALITY_KINDS else None)
            if dry_run:
                out["written"].append(f"{repo}/{directive_path(workspace, finding).name}")
                continue
            try:
                path = write_directive(workspace, finding, entry, now, check=check,
                                       suite=_quality_check(policy, repo, "suite"))
            except (OSError, RuntimeError) as exc:
                out["skipped"].append(f"{repo}: could not write directive: {exc}")
                continue
            out["written"].append(f"{repo}/{path.name}")
    return out
