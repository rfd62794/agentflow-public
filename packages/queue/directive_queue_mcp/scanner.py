"""
Pure scanning/parsing logic — no MCP, no I/O beyond the filesystem.

Deliberately read-only and stateless: status is derived by reading
`docs/directives/*.md` files that already exist across the workspace's
repos, not tracked in a second database. A directive's real state of
truth is the file itself (and, going forward, its Status/Assigned-to
row in Agents/templates/directive.template.md's §5 table) — mirroring
it into a separate store would just create a second thing that can
drift, the same way 16 AGENTS.md files sat uncommitted and one
directive hand-off got forgotten until someone wrote it down by hand.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from directive_queue_mcp import prose_deps
from directive_queue_mcp import scanner_parse_cache as _parse_cache
from directive_queue_mcp import queue_block as qb
from directive_queue_mcp import scanner_nodirs as _nd
from directive_queue_mcp import scratch_size
from directive_queue_mcp.scratch_clones import (  # noqa: F401  (re-exported: the scanner API)
    REASON_INDEX,
    REASON_UNREGISTERED,
    WORKSPACE_NAME,
    git_remote_urls,
    is_clone_of_workspace_sibling,
    registered_repo_index,
    registered_repo_names,
    summarize_findings,
    unregistered_checkout,
)
from directive_queue_mcp.workspace_shapes import (  # noqa: F401  (re-exported)
    _INFRA_DIRS,
    _is_linked_worktree,
    _resolved_ignore,
    is_scratch,
)

# Two real formats found in this workspace, not one invented in
# isolation: a markdown table row (this scanner's own §5 convention,
# per Agents/templates/directive.template.md) and a bold-label line
# (SvcHostConfig's pre-existing convention — "**Status:** Draft /
# Implemented / Superseded", found across 27 real directives there).
# Support both rather than dictating a single syntax to every repo.
_STATUS_ROW_RE = re.compile(
    r"^\|\s*Status\s*\|\s*(.+?)\s*\|\s*$|^\*\*Status:\*\*\s*(.+?)\s*$",
    re.IGNORECASE | re.MULTILINE,
)
_ASSIGNED_ROW_RE = re.compile(
    r"^\|\s*Assigned to\s*\|\s*(.+?)\s*\|\s*$|^\*\*Assigned to:\*\*\s*(.+?)\s*$",
    re.IGNORECASE | re.MULTILINE,
)
_UNCHECKED_RE = re.compile(r"^\s*-\s*\[ \]", re.MULTILINE)
_CHECKED_RE = re.compile(r"^\s*-\s*\[[xX]\]", re.MULTILINE)

# Placeholder tokens left over from an unfilled template — treat these
# the same as "not present" rather than as a real status/assignee.
_PLACEHOLDER_RE = re.compile(r"^\{\{.*\}\}$")


@dataclass(frozen=True)
class DirectiveInfo:
    repo: str
    path: Path
    title: str
    explicit_status: str | None
    assigned_to: str | None
    checked_count: int
    unchecked_count: int
    last_modified: float  # epoch seconds, filesystem mtime
    has_queue_block: bool = False
    branch: str | None = None
    base_branch: str | None = None
    queue_log: tuple[str, ...] = ()
    depends_on: tuple[str, ...] = ()
    base_commit: str | None = None
    # Text says "HOLD until X merges" but the queue block has no Depends on row —
    # a gate that only exists in prose. The doctor reports these.
    holds_without_depends: bool = False
    # The queue-block rows priority.band() reads: the Policy stamp a generator
    # wrote at creation, the Parent filename (or order slug — the overload is
    # documented on queue_block.QueueState.parent), and the manual Priority
    # override. Absent rows surface as None; band() derives around them.
    policy: str | None = None
    parent: str | None = None
    priority: str | None = None

    @property
    def queue_name(self) -> str:
        """The name the queue knows this row by - see scanner.queue_name."""
        return queue_name(self.path)

    @property
    def queue_label(self) -> str | None:
        """Block status when the directive is on the queue; a legacy bucket otherwise."""
        if self.has_queue_block:
            return self.explicit_status
        if self.explicit_status:
            return qb.legacy_bucket(self.explicit_status)
        return None

    @property
    def checklist_total(self) -> int:
        return self.checked_count + self.unchecked_count

    @property
    def checklist_ratio(self) -> float | None:
        if self.checklist_total == 0:
            return None
        return self.checked_count / self.checklist_total

    @property
    def status(self) -> str:
        """
        Best-known status. Only trusts the explicit §5 header
        (precise, author-stated) — see is_actionable for why the
        checklist ratio is deliberately NOT used to infer status.
        """
        if self.explicit_status:
            return self.explicit_status
        return "predates Status convention — check this repo's own ADR/completion-report for real status"

    @property
    def is_actionable(self) -> bool:
        """
        True only when there's an explicit, author-stated Status that
        isn't done — the §5 header convention this scanner was built
        alongside.

        Deliberately does NOT infer status from the checklist ratio.
        Verified against this workspace's real directives: this
        workspace's dominant convention pairs a directive (the spec,
        written before work starts) with a separate ADR or completion
        report (the record, written after) — the directive's own
        checklist is the plan, never checked off retroactively, done
        or not. Svc_Dashboard's Phase 168 directive is a confirmed
        example: fully implemented and recorded in ADR-148, but its
        own checklist still reads 0 checked — a naive ratio would call
        it "not started." Silence (no explicit header) means "check
        that repo's own convention directly," not "assume pending."
        """
        if self.has_queue_block:
            return self.explicit_status not in (None, "Done", "Superseded")
        if not self.explicit_status:
            return False
        status_lower = self.explicit_status.lower()
        # Substring match, not exact — real-world values vary ("Done",
        # "Completed and deployed", "Complete"). Confirmed against
        # Svc_Dashboard's Phase 139 directive ("Completed and deployed"),
        # which predates this scanner and proves an exact-match check
        # against "done"/"complete"/"completed" alone is too narrow.
        # "implemented" (past tense), not "implement" — SvcHostConfig's
        # own directives use both "Implemented and verified..." (done)
        # and "Approved — implement immediately" (an instruction, NOT
        # done) for the same bare word; only the past-tense form is a
        # safe done-signal.
        done_words = ("done", "complet", "supersed", "verified", "implemented")
        return not any(word in status_lower for word in done_words)


def _first_group(match: re.Match[str]) -> str | None:
    """Whichever alternative in the Status/Assigned-to regex matched —
    group 1 (table row) or group 2 (bold-label line)."""
    return match.group(1) or match.group(2)


def _clean(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    if not value or _PLACEHOLDER_RE.match(value):
        return None
    return value


_VERIFY_CLONE_PREFIX = "agentflow-verify-"

_LOG = logging.getLogger(__name__)
_REPORTED: set[tuple[str, str]] = set()      # (name, reason) already logged this process

def _is_disposable_clone(p: Path, registered: Iterable[str] = ()) -> bool:
    """A workspace folder the verify lane owns, not a real repo.

    The ``agentflow-verify-`` name prefix is a naming convention, so a folder
    the workspace index lists (``registered``, case-folded) is never taken for
    a throwaway on its name alone. A ``<name>.janitor.json`` lease sibling is
    real evidence and still wins. May raise OSError (an unreadable lease
    probe); discover_repos reports that as a finding."""
    if p.name.lower().startswith(_VERIFY_CLONE_PREFIX) \
            and p.name.casefold() not in registered:
        return True
    return (p.parent / f"{p.name}.janitor.json").exists()


def _report_once(findings: list[str], name: str, reason: str) -> None:
    """Record a discovery finding (name and reason) in ``findings`` and log it
    once per process, so a standing leftover is visible but not noisy."""
    findings.append(f"{name}: {reason}")
    if (name, reason) not in _REPORTED:
        _REPORTED.add((name, reason))
        _LOG.warning("repo discovery skipped %s: %s", name, reason)


def discover_repos_report(workspace_root: Path, *, ignore: Iterable[str] | None = None
                          ) -> tuple[list[Path], list[str]]:
    """discover_repos plus its findings: ``(repos, findings)``. A finding is
    ``"<name>: <reason>"`` for an entry that was skipped without being a plain
    skip-by-name - ``unreadable (PermissionError)`` or ``unregistered checkout
    (...)``. Nothing here raises for a single bad entry."""
    findings: list[str] = []
    try:
        if not workspace_root.is_dir():
            return [], findings
        children = sorted(workspace_root.iterdir())
    except OSError as exc:
        _report_once(findings, WORKSPACE_NAME, f"unreadable ({type(exc).__name__})")
        return [], findings
    ignored = _resolved_ignore(ignore)
    registered, index_problem = registered_repo_index(workspace_root)
    if index_problem:
        # fail open: with no usable index nothing is "unregistered"
        _report_once(findings, "Agents/REPOS.md", f"{REASON_INDEX} ({index_problem})")
    out: list[Path] = []
    for p in children:
        try:
            if not p.is_dir():
                continue
            if _is_disposable_clone(p, registered) or is_scratch(p.name, ignored):
                continue
            if not (p / ".git").exists() or _is_linked_worktree(p, workspace_root):
                continue
            if unregistered_checkout(p, registered, workspace_root, not index_problem):
                _report_once(findings, p.name, REASON_UNREGISTERED)
                continue
        except OSError as exc:
            _report_once(findings, p.name, f"unreadable ({type(exc).__name__})")
            continue
        out.append(p)
    return out, findings


def discover_repos(workspace_root: Path, *, ignore: Iterable[str] | None = None) -> list[Path]:
    """Every immediate subdirectory of workspace_root that is a real git repo.

    Verify-lane throwaway clones are skipped: anything named
    ``agentflow-verify-*`` (case-insensitive) unless the workspace index
    (``Agents/REPOS.md``) lists that exact name, and anything with a
    ``<name>.janitor.json`` sibling (the janitor's lease file marks the
    folder as a disposable clone). Without this, a leftover clone shows
    up as an unlisted repo in coverage and duplicates another repo's
    decisions rows.

    Scratch names are skipped too - is_scratch()'s shapes plus the
    ``[install] discovery_ignore`` list (``ignore`` overrides that list for
    tests). A scratch dir that happens to hold a .git is still scratch, not
    a repo the queue should track.

    A checkout that is not in the index and whose remotes are all local
    paths INTO another checkout of this workspace (a ``git clone`` of a
    sibling, e.g. a ``<repo>-verify-probe`` left in the workspace) is skipped
    as an "unregistered checkout"; one with no remote, any network remote, or
    a remote outside the workspace (bare mirror, UNC share) is kept, and an
    unusable index (missing, unreadable, no rows) disables the rule. Every filesystem probe is guarded: an unreadable entry is skipped
    and logged once, never raised (see discover_repos_report for the
    findings).

    Linked git worktrees (a ``.git`` file with ``gitdir: .../worktrees/...``)
    are skipped: they carry a second copy of the main checkout's directives, so
    every row would count twice. A ``.git`` file pointing anywhere else
    (submodule) still counts.
    """
    return discover_repos_report(workspace_root, ignore=ignore)[0]


def scratch_dirs(workspace_root: Path, *, ignore: Iterable[str] | None = None) -> list[Path]:
    """The workspace's scratch-named subdirectories - what discover_repos
    refuses to walk. .git is not required: a backup folder with no git dir is
    still the clutter the audit named. _INFRA_DIRS never appear - they are
    scratch by shape but are the harness's own dirs, never quarantine targets."""
    ignored = _resolved_ignore(ignore)
    try:
        children = sorted(workspace_root.iterdir())
    except OSError:
        return []
    return [p for p in children
            if p.is_dir() and p.name not in _INFRA_DIRS and is_scratch(p.name, ignored)]


def dir_size(path: Path) -> int:
    """Total bytes under a directory, best-effort and BOUNDED (scratch_size
    caps the walk; a truncated total is a floor - use scratch_size.bounded_walk
    for the flag)."""
    return scratch_size.bounded_walk(path)[0]


def scratch_line(workspace_root: Path, *, ignore: Iterable[str] | None = None,
                 state_dir: Path | str | None = None) -> str | None:
    """The ``workspace-scratch-dirs`` doctor line: the skipped names with a
    count and their total size, so the janitor's quarantine can be pointed at
    them deliberately. None when the workspace holds none. The size walk is
    bounded and (with ``state_dir``) TTL-cached; a stopped walk renders as
    ``>= X MiB (walk truncated)`` - a floor, not a measurement."""
    found = scratch_dirs(workspace_root, ignore=ignore)
    if not found:
        return None
    total, truncated = scratch_size.measure(found, state_dir=state_dir)
    size = f"{'>= ' if truncated else ''}{total / 1_048_576:.1f} MiB{' (walk truncated)' if truncated else ''}"
    names = ", ".join(p.name for p in found[:10])
    extra = f" +{len(found) - 10} more" if len(found) > 10 else ""
    return f"workspace-scratch-dirs: {len(found)} dirs, {size} - {names}{extra}"


def _directive_dirs(repo_path: Path) -> list[Path]:
    """Existing directives dirs: docs/directives (canonical) and a top-level
    directives/ (one repo family, 2026-11-04)."""
    return [d for d in (repo_path / "docs" / "directives",
                        repo_path / "directives") if d.is_dir()]


def discover_directive_files(repo_path: Path) -> list[Path]:
    dirs = _directive_dirs(repo_path)
    if not dirs:
        return []
    # Recursive: repos keep archive/, rebuild/ and history/ subdirectories of
    # directives, and a twin under one of them is a real queue row - invisible
    # to a top-level glob, it was unaddressable AND still dispatchable under
    # its basename (2026-10-14, the rebuild/ collision).
    return sorted(
        p for d in dirs for p in d.rglob("*.md")
        if p.name.upper() != "TEMPLATE.MD"
    )


def queue_name(path: Path) -> str:
    """The directive's name inside docs/directives/ - 'Foo.md' for a top-level
    file (identical to path.name, so every existing record and wire payload
    stays byte-for-byte), 'rebuild/Foo.md' for a file under a subdirectory.

    This is the queue's row key: claims, run records and listings carry it so
    two same-named files never collapse into one row. Anything outside a
    docs/directives/ tree falls back to the basename."""
    parts = Path(path).parts
    for i in range(len(parts) - 1, -1, -1):
        if parts[i] == "directives":
            return PurePosixPath(*parts[i + 1:]).as_posix()
    return Path(path).name


def repo_root(path: Path) -> Path:
    """The repo root a directive lives under - path.parents[2] for a top-level
    file under docs/directives/, deeper for 'docs/directives/rebuild/Foo.md',
    parents[1] for a repo keeping a top-level directives/ dir. Outside a
    directives/ tree the parents[2] convention still applies."""
    path = Path(path)
    parents = path.parents
    for i in range(len(parents) - 1):
        if parents[i].name != "directives":
            continue
        if parents[i + 1].name == "docs":
            return parents[i + 2] if i + 2 < len(parents) else Path(path.anchor)
        return parents[i + 1]
    return parents[2] if len(parents) > 2 else Path(path.anchor)


def parse_directive(repo_name: str, path: Path, text: str | None = None) -> DirectiveInfo:
    if text is None:
        text = path.read_text(encoding="utf-8", errors="replace")

    title_match = re.search(r"^#\s+(.+)$", text, re.MULTILINE)
    title = title_match.group(1).strip() if title_match else path.stem

    status_match = _STATUS_ROW_RE.search(text)
    assigned_match = _ASSIGNED_ROW_RE.search(text)

    block = qb.parse(text)
    if block is not None:
        explicit_status, assigned_to = block.status, block.assigned_to
    else:
        explicit_status = _clean(_first_group(status_match)) if status_match else None
        assigned_to = _clean(_first_group(assigned_match)) if assigned_match else None

    return DirectiveInfo(
        repo=repo_name,
        path=path,
        title=title,
        explicit_status=explicit_status,
        assigned_to=assigned_to,
        checked_count=len(_CHECKED_RE.findall(text)),
        unchecked_count=len(_UNCHECKED_RE.findall(text)),
        last_modified=path.stat().st_mtime,
        has_queue_block=block is not None,
        branch=block.branch if block else None,
        base_branch=block.base_branch if block else None,
        queue_log=block.log if block else (),
        depends_on=tuple(block.depends_on) if block else (),
        base_commit=block.base_commit if block else None,
        holds_without_depends=bool(prose_deps.uncovered(text, block)),
        policy=block.policy if block else None,
        parent=block.parent if block else None,
        priority=block.priority if block else None,
    )


def _nodirs_cache_path() -> Path | None:
    try:
        from directive_queue_mcp import config
        state_dir = config._state_dir()
    except Exception:                                                    # noqa: BLE001
        return None
    return Path(state_dir) / "scanner-nodirs.json" if state_dir else None


def _nodirs_load() -> tuple[dict, Path | None]:
    path = _nodirs_cache_path()
    return _nd.load_cache(path), path


def memoized_scan():
    """A per-pass scan seam (WP6): the first call for a workspace does the
    real scan_workspace, later calls return the same list - one workspace walk
    per pass no matter how many pulse phases ask."""
    cache: dict = {}
    def scan(workspace_root) -> list[DirectiveInfo]:
        key = str(Path(workspace_root))
        if key not in cache:
            cache[key] = scan_workspace(Path(workspace_root))
        return list(cache[key])
    return scan


def scan_workspace(workspace_root: Path) -> list[DirectiveInfo]:
    nodirs, nodirs_path = _nodirs_load()
    changed = False
    results: list[DirectiveInfo] = []
    for repo_path in discover_repos(workspace_root):
        key = str(repo_path)
        # cache-eligible only while the repo has no directives dirs at all -
        # a dir that exists gets walked every pass (see scanner_nodirs).
        sig = None if _directive_dirs(repo_path) else _nd.nodirs_signature(repo_path)
        if sig is not None and nodirs.get(key) == sig:
            continue                                # known no-directives, unchanged
        files = discover_directive_files(repo_path)
        if not files:
            if sig is not None:
                if nodirs.get(key) != sig:
                    nodirs[key] = sig
                    changed = True
            elif key in nodirs:
                nodirs.pop(key)                     # dirs appeared: drop the stale mark
                changed = True
            continue
        if key in nodirs:
            nodirs.pop(key)
            changed = True
        for directive_path in files:
            try:
                results.append(_parse_cache.cached(repo_path.name, directive_path, parse_directive))
            except OSError:
                continue  # unreadable file — skip rather than fail the whole scan
    if changed:
        _nd.save_cache(nodirs_path, nodirs)
    _parse_cache.prune(workspace_root, {(str(i.path), i.repo) for i in results})
    return results


# ------------------------------------------------------------------ refill scan
#
# The connector between the direction-doc layer and the queue: a repo whose
# docs/DIRECTION.md names real next steps but whose docs/directives/ has no
# active item gets a Draft stub from the tick (agentflow_loop.refill writes it).

@dataclass(frozen=True)
class RefillCandidate:
    repo: str
    direction: Path                 # the repo's docs/DIRECTION.md
    excerpt: str                    # first substantive Next-steps line (the stub's title)
    phase: str = ""                 # suggested PhaseNNN number, "" when nothing is numbered
    phase_convention: bool = False  # the repo's newest Done directive is named PhaseNNN_*


_NEXT_STEPS_HEADING_RE = re.compile(r"^##\s+Next steps\b[^\n]*$", re.IGNORECASE | re.MULTILINE)
_NEXT_HEADING_RE = re.compile(r"^##\s", re.MULTILINE)
# An unfilled direction.template.md leaves {{...}} spans behind; they are
# scaffolding, not intent, so a section made only of them is empty.
_PLACEHOLDER_SPAN_RE = re.compile(r"\{\{.*?\}\}", re.DOTALL)
_LIST_MARKER_RE = re.compile(r"^(?:[-*+]|\d+[.)])(?:\s+|$)")
# Phase signals feeding the same max+1 suggestion: PhaseNNN in a directive
# filename, a `| Phase | N |` row, and the older `Phase: N` prose convention.
_PHASE_NAME_RE = re.compile(r"Phase0*(\d+)")
_PHASE_ROW_RE = re.compile(r"^\|\s*Phase\s*\|\s*0*(\d+)", re.IGNORECASE | re.MULTILINE)
_PHASE_LABEL_RE = re.compile(r"\bPhase\s*:\s*0*(\d+)", re.IGNORECASE)
_PHASE_CONVENTION_RE = re.compile(r"^Phase\d+_")


def _next_steps_excerpt(path: Path) -> str:
    """The first substantive line of a direction doc's `## Next steps`, or "".

    Placeholder spans and bare list markers do not count: an unfilled template
    is a section with no intent in it, and intent is the whole eligibility test.
    """
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    match = _NEXT_STEPS_HEADING_RE.search(text)
    if not match:
        return ""
    rest = text[match.end():]
    end = _NEXT_HEADING_RE.search(rest)
    section = rest[: end.start()] if end else rest
    for line in _PLACEHOLDER_SPAN_RE.sub("", section).splitlines():
        line = _LIST_MARKER_RE.sub("", line.strip()).strip()
        if line:
            return line
    return ""


def _suggested_phase(infos: list[tuple[Path, DirectiveInfo]]) -> str:
    """max+1 across PhaseNNN filenames, `| Phase |` rows and `Phase:` labels, "" if none."""
    highest = 0
    for path, _info in infos:
        match = _PHASE_NAME_RE.search(path.name)
        if match:
            highest = max(highest, int(match.group(1)))
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for pattern in (_PHASE_ROW_RE, _PHASE_LABEL_RE):
            for found in pattern.finditer(text):
                highest = max(highest, int(found.group(1)))
    return f"{highest + 1:03d}" if highest else ""


def _phase_convention(infos: list[tuple[Path, DirectiveInfo]]) -> bool:
    """Does the repo's most recently touched Done directive follow PhaseNNN_<name>.md?"""
    done = [(info.last_modified, path.name) for path, info in infos
            if info.queue_label in ("Done", "Done (legacy)")]
    if not done:
        return False
    return bool(_PHASE_CONVENTION_RE.match(max(done)[1]))


def refill_candidates(
    workspace_root: Path, *, protected: Iterable[str] = (), inactive: Iterable[str] = ()
) -> list[RefillCandidate]:
    """Repos that declared intent in docs/DIRECTION.md and have no active directive.

    "No active" uses DirectiveInfo.is_actionable - the codebase's vetted
    definition - so Review and Blocked count too, not only the four statuses the
    caller enumerates: an item awaiting Robert or a requeue is still open work
    and the repo is already covered. A missing docs/directives/ dir is fine -
    the writer creates it. Protected repos are excluded HERE, in the scanner,
    so they can never surface downstream at all.
    """
    try:
        from directive_queue_mcp import config as _config
        protected_names = set(_config.PROTECTED_REPOS)
    except Exception:
        protected_names = set()
    protected_names |= set(protected)
    inactive_names = set(inactive)

    out: list[RefillCandidate] = []
    for repo_path in discover_repos(workspace_root):
        name = repo_path.name
        if name in protected_names or name in inactive_names:
            continue
        direction = repo_path / "docs" / "DIRECTION.md"
        excerpt = _next_steps_excerpt(direction)
        if not excerpt:
            continue
        infos: list[tuple[Path, DirectiveInfo]] = []
        for path in discover_directive_files(repo_path):
            try:
                infos.append((path, parse_directive(name, path)))
            except OSError:
                continue
        if any(info.is_actionable for _, info in infos):
            continue                        # any one active item covers the repo
        out.append(RefillCandidate(
            repo=name, direction=direction, excerpt=excerpt,
            phase=_suggested_phase(infos), phase_convention=_phase_convention(infos),
        ))
    return out
