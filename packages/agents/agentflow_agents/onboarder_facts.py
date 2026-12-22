"""Repo Onboarder phase 1: the facts schema and the deterministic scanner.

The Briefer (docs/superpowers/specs/2026-10-24-repo-onboarder-design.md) needs
evidence-tagged facts about a repo Robert has half-forgotten. This module is
the deterministic half of that: ``scan_facts`` reads a repo only through the
``GitReader`` seam (agentflow_agents.onboarder_git) on a ref - never a working
checkout, never repo code - and returns a ``FactsReport`` (schema_version 1)
that serialises byte-identically for the same seam answers and the same
injected clock. No model call anywhere.

Safety rules (directive section 3c):

- A commit whose subject starts ``Queue:`` is harness bookkeeping: counted in
  ``bookkeeping_count``, excluded from cadence, idleness, authors and
  most-changed.
- Skip-list paths (``onboarder_git.skip_reason``) are listed in ``skipped``
  and never opened: ``GitReader.show`` is never called for them.
- Only blobs that decode as UTF-8 and are at most ``MAX_BLOB_BYTES`` are
  scanned for TODO/FIXME and entry-point lines; anything else lands the
  file's fact in ``unknown``, never a guessed value.
- Whether the test command runs is a later phase, so ``unknown`` always
  carries ``test_command_runs``.
"""

from __future__ import annotations

import fnmatch
import json
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone

from agentflow_agents.onboarder_git import CommitRow, GitReader, skip_reason

SCHEMA_VERSION = 1
BOOKKEEPING_PREFIX = "Queue:"
MAX_BLOB_BYTES = 200 * 1024
MAX_HITS = 20
CADENCE_BUCKETS = 6
CADENCE_BUCKET_DAYS = 30
MOST_CHANGED_TOP = 10

# --- file classification ----------------------------------------------------

_ENTRY_BASENAMES = frozenset({"main.py", "__main__.py", "app.py", "manage.py"})
_ENTRY_SOURCES = frozenset({"pyproject.toml", "package.json"})
_DEP_NAMES = frozenset({
    "pyproject.toml", "setup.py", "setup.cfg", "pipfile", "pipfile.lock",
    "poetry.lock", "uv.lock", "package.json", "package-lock.json", "yarn.lock",
    "pnpm-lock.yaml", "cargo.toml", "cargo.lock", "go.mod", "go.sum",
    "gemfile", "gemfile.lock", "composer.json", "composer.lock", "pom.xml",
    "build.gradle", "build.gradle.kts", "environment.yml", "environment.yaml",
})
_DEP_PATTERNS = ("requirements*.txt",)
_TEST_DIRS = frozenset({"test", "tests", "__tests__"})
_TEST_PATTERNS = ("test_*", "*_test.*", "*.test.*", "*.spec.*")
_TODO = re.compile(r"\bTODO\b")
_FIXME = re.compile(r"\bFIXME\b")
_PKG_KEY = re.compile(r'^\s*"(main|bin)"\s*:')
_ASSIGN = re.compile(r"^[A-Za-z0-9_.-]+\s*=")


def _basename(path: str) -> str:
    return path.rsplit("/", 1)[-1]


def _ext(path: str) -> str:
    base = _basename(path)
    return base.rsplit(".", 1)[-1].lower() if "." in base else ""


def _is_test_path(path: str) -> bool:
    parts = path.split("/")
    if any(part in _TEST_DIRS for part in parts[:-1]):
        return True
    base = parts[-1].lower()
    return any(fnmatch.fnmatchcase(base, p) for p in _TEST_PATTERNS)


def _is_dependency_file(path: str) -> bool:
    base = _basename(path).lower()
    return base in _DEP_NAMES or any(
        fnmatch.fnmatchcase(base, p) for p in _DEP_PATTERNS
    )


def _decode(blob: bytes | None) -> str | None:
    """UTF-8 text under the byte cap, else None (the fact goes to unknown)."""
    if blob is None or len(blob) > MAX_BLOB_BYTES:
        return None
    try:
        return blob.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _pyproject_scripts(path: str, lines: list[str]) -> list[EntryPoint]:
    out, in_scripts = [], False
    for i, line in enumerate(lines, 1):
        stripped = line.strip()
        if stripped.startswith("["):
            in_scripts = stripped == "[project.scripts]"
            continue
        if in_scripts and _ASSIGN.match(stripped):
            out.append(EntryPoint(path=path, line=i, kind="console_script"))
    return out


def _package_keys(path: str, lines: list[str]) -> list[EntryPoint]:
    out = []
    for i, line in enumerate(lines, 1):
        m = _PKG_KEY.match(line)
        if m:
            out.append(EntryPoint(path=path, line=i, kind="package_" + m.group(1)))
    return out


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _parse_ts(text: str) -> datetime:
    return _aware(datetime.fromisoformat(text.strip()))


# --- the report schema (directive 3b) ----------------------------------------


@dataclass(frozen=True)
class CommitsFacts:
    human_count: int
    bookkeeping_count: int
    first_human: CommitRow | None
    last_human: CommitRow | None
    cadence: list[int]  # human commits per 30-day bucket, bucket 0 = newest
    idle_days: int | None


@dataclass(frozen=True)
class EntryPoint:
    path: str
    line: int
    kind: str  # "file" | "console_script" | "package_main" | "package_bin"


@dataclass(frozen=True)
class Hit:
    path: str
    line: int


@dataclass(frozen=True)
class Skipped:
    path: str
    reason: str


@dataclass(frozen=True)
class ChangedFile:
    path: str
    count: int


def _row_to_dict(row: CommitRow | None) -> dict | None:
    if row is None:
        return None
    return {"hash": row.hash, "iso_date": row.iso_date,
            "author": row.author, "subject": row.subject}


def _row_from_dict(d: dict | None) -> CommitRow | None:
    if d is None:
        return None
    return CommitRow(d["hash"], d["iso_date"], d["author"], d["subject"])


@dataclass(frozen=True)
class FactsReport:
    """The Briefer's fact tree. Round-trips through to_json()/from_json()."""

    repo: str
    ref: str
    head: str
    commits: CommitsFacts
    authors: dict[str, int]
    languages: dict[str, int]
    entry_points: list[EntryPoint]
    test_files: list[str]
    dependency_files: list[str]
    todo_count: int
    fixme_count: int
    todo_hits: list[Hit]
    fixme_hits: list[Hit]
    most_changed: list[ChangedFile]
    skipped: list[Skipped]
    unknown: list[str]
    schema_version: int = SCHEMA_VERSION

    def to_dict(self) -> dict:
        return {
            "schema_version": self.schema_version,
            "repo": self.repo,
            "ref": self.ref,
            "head": self.head,
            "commits": {
                "human_count": self.commits.human_count,
                "bookkeeping_count": self.commits.bookkeeping_count,
                "first_human": _row_to_dict(self.commits.first_human),
                "last_human": _row_to_dict(self.commits.last_human),
                "cadence": list(self.commits.cadence),
                "idle_days": self.commits.idle_days,
            },
            "authors": dict(self.authors),
            "languages": dict(self.languages),
            "entry_points": [{"path": e.path, "line": e.line, "kind": e.kind}
                             for e in self.entry_points],
            "test_files": list(self.test_files),
            "dependency_files": list(self.dependency_files),
            "todo_count": self.todo_count,
            "fixme_count": self.fixme_count,
            "todo_hits": [{"path": h.path, "line": h.line} for h in self.todo_hits],
            "fixme_hits": [{"path": h.path, "line": h.line} for h in self.fixme_hits],
            "most_changed": [{"path": m.path, "count": m.count}
                             for m in self.most_changed],
            "skipped": [{"path": s.path, "reason": s.reason} for s in self.skipped],
            "unknown": list(self.unknown),
        }

    @classmethod
    def from_dict(cls, d: dict) -> FactsReport:
        c = d["commits"]
        return cls(
            repo=d["repo"], ref=d["ref"], head=d["head"],
            commits=CommitsFacts(
                human_count=c["human_count"],
                bookkeeping_count=c["bookkeeping_count"],
                first_human=_row_from_dict(c["first_human"]),
                last_human=_row_from_dict(c["last_human"]),
                cadence=list(c["cadence"]),
                idle_days=c["idle_days"],
            ),
            authors=dict(d["authors"]),
            languages=dict(d["languages"]),
            entry_points=[EntryPoint(**e) for e in d["entry_points"]],
            test_files=list(d["test_files"]),
            dependency_files=list(d["dependency_files"]),
            todo_count=d["todo_count"],
            fixme_count=d["fixme_count"],
            todo_hits=[Hit(**h) for h in d["todo_hits"]],
            fixme_hits=[Hit(**h) for h in d["fixme_hits"]],
            most_changed=[ChangedFile(**m) for m in d["most_changed"]],
            skipped=[Skipped(**s) for s in d["skipped"]],
            unknown=list(d["unknown"]),
            schema_version=d.get("schema_version", SCHEMA_VERSION),
        )

    def to_json(self) -> str:
        """Canonical JSON: sorted keys, no spaces - byte-identical per input."""
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_json(cls, text: str) -> FactsReport:
        return cls.from_dict(json.loads(text))


# --- the scanner --------------------------------------------------------------


def scan_facts(git: GitReader, repo: str, ref: str = "origin/main",
               now: datetime | None = None) -> FactsReport:
    """Collect the FactsReport for one repo, read only through the seam at ref.

    ``now`` is the injected clock; pass one in tests so output is
    deterministic. Skip-list paths are listed in ``skipped`` and never read.
    """
    now = _aware(now or datetime.now(timezone.utc))
    tree = git.ls_tree(ref)
    commits = git.log(ref)

    skipped = sorted(
        (Skipped(path=p, reason=r) for p in tree if (r := skip_reason(p))),
        key=lambda s: s.path,
    )
    skipped_paths = {s.path for s in skipped}
    live = sorted(p for p in tree if p not in skipped_paths)

    human = [c for c in commits if not c.subject.startswith(BOOKKEEPING_PREFIX)]
    unknown: list[str] = ["test_command_runs"]  # rule 4: never executed
    head = commits[0].hash if commits else ""
    if not commits:
        unknown.append("head")

    if human:
        last_human, first_human = human[0], human[-1]
        idle_days = (now - _parse_ts(last_human.iso_date)).days
        cadence = [0] * CADENCE_BUCKETS
        for c in human:
            age = max(0, (now - _parse_ts(c.iso_date)).days)
            bucket = age // CADENCE_BUCKET_DAYS
            if bucket < CADENCE_BUCKETS:
                cadence[bucket] += 1
    else:
        last_human = first_human = None
        idle_days = None
        cadence = [0] * CADENCE_BUCKETS
        unknown += ["cadence", "idle_days"]

    authors = Counter(c.author for c in human)

    bookkeeping = {c.hash for c in commits
                   if c.subject.startswith(BOOKKEEPING_PREFIX)}
    touches: Counter[str] = Counter()
    for h, paths in git.log_files(ref, len(commits)):
        if h in bookkeeping:
            continue
        for p in set(paths):
            if not skip_reason(p):
                touches[p] += 1
    most_changed = sorted(
        (ChangedFile(path=p, count=n) for p, n in touches.items()),
        key=lambda c: (-c.count, c.path),
    )[:MOST_CHANGED_TOP]

    languages = Counter(_ext(p) for p in live)
    test_files = [p for p in live if _is_test_path(p)]
    dependency_files = [p for p in live if _is_dependency_file(p)]

    entry_points: list[EntryPoint] = []
    todo_hits: list[Hit] = []
    fixme_hits: list[Hit] = []
    todo_count = fixme_count = 0
    for path in live:
        base = _basename(path)
        if base in _ENTRY_BASENAMES:
            entry_points.append(EntryPoint(path=path, line=1, kind="file"))
        try:
            blob = git.show(ref, path)
        except Exception:
            blob = None
        text = _decode(blob)
        if text is None:
            unknown.append(f"todo_scan:{path}")
            if base in _ENTRY_SOURCES:
                unknown.append(f"entry_points:{path}")
            continue
        lines = text.splitlines()
        for i, line in enumerate(lines, 1):
            n_todo = len(_TODO.findall(line))
            n_fixme = len(_FIXME.findall(line))
            if n_todo:
                todo_count += n_todo
                if len(todo_hits) < MAX_HITS:
                    todo_hits.append(Hit(path=path, line=i))
            if n_fixme:
                fixme_count += n_fixme
                if len(fixme_hits) < MAX_HITS:
                    fixme_hits.append(Hit(path=path, line=i))
        if base == "pyproject.toml":
            entry_points += _pyproject_scripts(path, lines)
        elif base == "package.json":
            entry_points += _package_keys(path, lines)

    return FactsReport(
        repo=repo, ref=ref, head=head,
        commits=CommitsFacts(
            human_count=len(human),
            bookkeeping_count=len(commits) - len(human),
            first_human=first_human,
            last_human=last_human,
            cadence=cadence,
            idle_days=idle_days,
        ),
        authors=dict(sorted(authors.items())),
        languages=dict(sorted(languages.items())),
        entry_points=sorted(entry_points, key=lambda e: (e.path, e.line)),
        test_files=test_files,
        dependency_files=dependency_files,
        todo_count=todo_count,
        fixme_count=fixme_count,
        todo_hits=todo_hits,
        fixme_hits=fixme_hits,
        most_changed=most_changed,
        skipped=skipped,
        unknown=sorted(set(unknown)),
    )
