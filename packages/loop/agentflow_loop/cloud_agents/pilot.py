"""The Tower pilot's pure gates: PR class, repo/class/builder refusal, spend.

Cloud_Agents_Tower_Pilot_Directive WP2: on an install whose
[cloud_agents.pilot] table is present, EVERY cloud-devin launch is a
read-only review of a named pull request - never a builder run. The gates:
the repo must be in allowed_repos and unprotected, the PR must classify
wholly inside allowed_pr_classes (docs-only or test-only), and its builder
must not have been a cloud-devin session (builder != verifier).

Everything here is pure: no subprocess, no HTTP, no ledger writes.
runs.jsonl rows arrive as dicts; the config arrives as settings.PilotCaps.
Every check fails closed.
"""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import PurePosixPath

DOCS = "docs"
TESTS = "tests"
OTHER = "other"

#: A path segment that means "this PR is not a review candidate": deploy,
#: publish and install dirs and CI workflow dirs (WP2's fail-closed list).
_BLOCKED_SEGMENTS = frozenset(
    {"deploy", "publish", "install", "ci", "workflows"})

#: Secret-like filename globs, matched on the basename, case-insensitive.
_SECRET_NAMES = (
    ".env", ".env.*", "*.env", "*.pem", "*.key", "*.p12", "*.pfx",
    "*credentials*", "*.secret", "*.secrets", "id_rsa*", "*.kubeconfig")

#: The line a review row carries to name its pull request - a bare number or
#: a pull URL. `Review-PR: 123`, `Review-PR: #123`, or the GitHub /pull/ form.
_PR_NUMBER = re.compile(
    r"^\s*Review-PR:\s*#\s*(?P<n>\d+)\s*$", re.IGNORECASE | re.MULTILINE)
_PR_URL = re.compile(
    r"^\s*Review-PR:\s*https?://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/"
    r"pull/(?P<n>\d+)\b", re.IGNORECASE | re.MULTILINE)
_PR_BARE = re.compile(
    r"^\s*Review-PR:\s*(?P<n>\d+)\s*$", re.IGNORECASE | re.MULTILINE)

#: service.create's child-name shape: <parent stem>__<n>_<slug>_Directive.
_CHILD = re.compile(r"^.+__\d+_(?P<slug>.+)_Directive$", re.IGNORECASE)


def review_target(directive_text: str) -> int | None:
    """The PR number a review row names in its `Review-PR:` line, else None -
    a row that names no PR is not a reviewable launch under the pilot."""
    for pattern in (_PR_URL, _PR_NUMBER, _PR_BARE):
        match = pattern.search(directive_text or "")
        if match:
            return int(match.group("n"))
    return None


def _segments(path: str) -> tuple:
    parts = PurePosixPath(str(path).replace("\\", "/")).parts
    return tuple(p for p in parts if p not in (".", "/"))


def _classify_path(path: str) -> str:
    segs = _segments(path)
    if not segs:
        return OTHER
    name = segs[-1].lower()
    dirs = tuple(s.lower() for s in segs[:-1])
    if any(fnmatch.fnmatchcase(name, pat) for pat in _SECRET_NAMES):
        return OTHER
    if any(s in _BLOCKED_SEGMENTS for s in dirs):
        return OTHER
    if name.endswith(".md") or "docs" in dirs:
        return DOCS
    if (any(s == "tests" or s.startswith("tests_") for s in dirs)
            or re.fullmatch(r"test_.*\.py", name)):
        return TESTS
    return OTHER


def classify_pr(paths) -> str:
    """"docs" | "tests" | "other" for the whole PR. Fail closed: an empty or
    missing list, a mixed PR, a deploy/CI path or a secret-like filename are
    all "other" - only a wholly-docs or wholly-tests PR earns its class."""
    if not paths:
        return OTHER
    classes = {_classify_path(p) for p in paths if str(p).strip()}
    if classes == {DOCS}:
        return DOCS
    if classes == {TESTS}:
        return TESTS
    return OTHER


def _repo_matches(entry: str, repo: str) -> bool:
    """allowed_repos entries are acct/name or a bare repo name; either form
    may name `repo`."""
    entry = str(entry)
    return entry == repo or entry.rsplit("/", 1)[-1] == repo


def pilot_gate(repo: str, classes, cfg, protected, *,
               builder_where: str = "") -> str | None:
    """A refusal reason, or None when the PR may be reviewed. Every check is
    fail-closed - an empty allowed_repos refuses everything, which is how a
    configured-but-unlisted install stays off. `builder_where` is the run
    row's `where` for the PR's head branch: a cloud-devin-built PR may not be
    reviewed by cloud-devin (builder != verifier)."""
    if repo in set(protected or ()):
        return f"{repo} is a protected repo"
    pilot = getattr(cfg, "pilot", None)
    allowed = getattr(pilot, "allowed_repos", ()) or ()
    if not any(_repo_matches(entry, repo) for entry in allowed):
        return f"{repo} is not in pilot.allowed_repos"
    if builder_where == "cloud-devin":
        return "the PR was built by a cloud-devin session (builder != verifier)"
    classes = set(classes or ())
    allowed_classes = set(getattr(pilot, "allowed_pr_classes", ()) or ())
    if not classes or classes - allowed_classes:
        return f"PR class {sorted(classes) or ['?']} is outside allowed_pr_classes"
    if len(classes) != 1:
        return f"the PR touches more than one class {sorted(classes)}"
    return None


def _file_slug(file: str) -> str:
    """The slug a runs.jsonl `file` implies - session_watch._slug's rule: the
    slug inside a spawn child's name, else the stem minus _Directive."""
    stem = PurePosixPath(str(file).replace("\\", "/")).stem
    match = _CHILD.match(stem)
    if match:
        return match.group("slug")
    return stem[: -len("_Directive")] if stem.endswith("_Directive") else stem


def _branch_candidates(repo: str, row: dict) -> set:
    """The branches a run row may have produced: its own `branch` field
    (post-pilot cloud rows carry it), the dispatcher's branch_name for the
    file, and the spawn child's directive/<slug> form."""
    out = set()
    branch = str(row.get("branch") or "")
    if branch:
        out.add(branch)
    file = str(row.get("file") or "")
    if not file:
        return out
    try:
        from directive_queue_mcp import worktree
        out.add(worktree.branch_name(repo, file))
    except Exception:                                            # noqa: BLE001
        pass
    out.add(f"directive/{_file_slug(file)}")
    return out


def builder_where(repo: str, branch: str, rows) -> str:
    """The `where` of the newest run row that produced `branch`
    ("cloud-devin", "local" or "" when nothing matches). Local builder rows
    carry no branch - theirs derives from the file name."""
    if not branch:
        return ""
    found = ""
    for row in rows or ():
        if str(row.get("repo") or "") != repo:
            continue
        if branch in _branch_candidates(repo, row):
            found = str(row.get("where") or "local")
    return found


@dataclass(frozen=True)
class Spend:
    """The pilot's metered totals over devin cloud sessions."""
    day_acus: float = 0.0
    month_acus: float = 0.0
    sessions_today: int = 0


def _sessions(rows) -> list:
    """cloud-devin rows grouped into sessions on provider_session_id - the
    open row and its closing row are ONE session (lane._sessions' rule,
    re-implemented so pilot.py stays free of lane)."""
    groups: dict[str, list] = {}
    order: list[str] = []
    for i, row in enumerate(rows or ()):
        if row.get("where") != "cloud-devin":
            continue
        key = str(row.get("provider_session_id") or f"_row_{i}")
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(row)
    return [groups[k] for k in order]


def _started(session) -> datetime | None:
    stamps = []
    for row in session:
        try:
            stamps.append(datetime.fromisoformat(str(row.get("started"))))
        except (TypeError, ValueError):
            continue
    return min(stamps) if stamps else None


def _acus(session, session_cap: float) -> float:
    """The session's recorded ACUs, or session_cap when none of its rows
    reports a figure - the API may not report per-session ACU, so an
    unreported session prices at the cap (conservative)."""
    for row in session:
        value = row.get("acus")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
    return float(session_cap or 0)


def spend(rows, now: datetime, session_cap: float = 0) -> Spend:
    """ACUs summed per day and calendar month from runs.jsonl, plus the
    sessions-started-today count max_prs_per_day reads."""
    day_acus = month_acus = 0.0
    sessions_today = 0
    for session in _sessions(rows):
        started = _started(session)
        if started is None:
            continue
        acus = _acus(session, session_cap)
        if started.date() == now.date():
            day_acus += acus
            sessions_today += 1
        if (started.year, started.month) == (now.year, now.month):
            month_acus += acus
    return Spend(day_acus=day_acus, month_acus=month_acus,
                 sessions_today=sessions_today)
