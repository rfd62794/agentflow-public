"""Workspace ownership passes (Workspace_Ownership_All_Repos_Directive).

Three read-only views over the workspace root, all built on scanner.py's
existing classification machinery - same judgment calls, never a second
opinion:

- ``excluded_inventory``: every workspace child ``discover_repos`` refuses,
  classified (linked-worktree / verify-clone / scratch / infra / non-repo)
  with its owner repo, age and dirty state. The lane reports only - reclaim
  still goes through the janitor's reapers, never through this code.
- ``assess_repo`` / ``enrollment_plan``: a file-only repo assessment plus the
  minimum harness contract the repo is missing. The plan proposes artifacts
  (AGENTS.md verify line, [verify.recipes] stanza, repoman grant); it writes
  nothing into the repo - adaptation lands through the normal directive/PR
  path. Re-running on an enrolled repo yields an empty plan (no-op diff).
- ``workspace_sweep``: per-repo existing-work rows - dirty tree, unmerged
  ``directive/*`` branches, linked worktrees, open PRs (injected seam).
  Read-only like the doctor's workspace-health checks.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from directive_queue_mcp import scanner

# ---------------------------------------------------------------- git seam

_TIMEOUT_S = 30
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def _git(repo_path: Path, *args: str) -> tuple[int, str]:
    """``git -C <path> <args>`` -> (returncode, stdout). Never raises."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_path), *args],
            capture_output=True, text=True, timeout=_TIMEOUT_S,
            creationflags=_NO_WINDOW)
        return proc.returncode, proc.stdout or ""
    except (OSError, subprocess.TimeoutExpired):
        return -1, ""


def _dirty(repo_path: Path, git=None) -> bool | None:
    """Uncommitted work (porcelain non-empty); None when unmeasurable."""
    code, out = (git or _git)(repo_path, "status", "--porcelain")
    return bool(out.strip()) if code == 0 else None


def _age_days(path: Path, now: float | None = None) -> float:
    """Days since the directory's own mtime, floor 0."""
    try:
        return max(0.0, ((now or time.time()) - path.stat().st_mtime) / 86400)
    except OSError:
        return -1.0


# ------------------------------------------------------- excluded-shape lane


@dataclass(frozen=True)
class ExcludedDir:
    """One workspace child ``discover_repos`` does not scan."""
    name: str
    path: Path
    kind: str          # linked-worktree | verify-clone | scratch | infra | non-repo
    owner: str | None  # owning repo for worktrees/verify clones
    age_days: float
    dirty: bool | None  # None = not a git dir or unmeasurable
    detail: str = ""


def _worktree_owner(path: Path) -> str | None:
    """The owning repo of a linked worktree: ``gitdir: <main>/.git/worktrees/<n>``
    names the main checkout dir, whose folder name is the repo name."""
    try:
        first = (path / ".git").read_text(
            encoding="utf-8", errors="replace").splitlines()[:1]
    except OSError:
        return None
    target = (first[0].partition(":")[2].strip() if first else "").replace("\\", "/")
    main = target.partition("/.git/worktrees/")[0]
    return Path(main).name if main else None


def _janitor_lease(path: Path) -> dict:
    """A ``<name>.janitor.json`` sibling's contents; {} when absent/unreadable."""
    try:
        data = json.loads((path.parent / f"{path.name}.janitor.json")
                          .read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def excluded_inventory(workspace_root: Path, *, now: float | None = None,
                       git=None, ignore=None,
                       dirty_budget_s: float | None = None) -> list[ExcludedDir]:
    """Every workspace child ``discover_repos`` refuses, classified.

    Worktree owners come from the ``.git`` pointer's main checkout; verify
    clones from the janitor lease's repo field when it has one. Infra dirs
    (.worktrees) are reported as one row AND walked for their children - the
    harness's linked worktrees are the lane's biggest excluded shape and get
    per-dir rows of their own. ``dirty`` is only measured on real git dirs;
    ``dirty_budget_s`` bounds that probe by wall clock (oldest-modified dirs
    first) - deferred dirs report dirty=None, the same "stale beats missing"
    posture stale_worktree_sweep takes. Read-only: nothing here deletes,
    quarantines or reaps - that stays the janitor's job.
    """
    import time as _time
    t0 = _time.monotonic()
    root = Path(workspace_root)
    discovered = {p.name for p in scanner.discover_repos(root, ignore=ignore)}
    ignored = scanner._resolved_ignore(ignore)
    try:
        children = [p for p in sorted(root.iterdir())
                    if p.is_dir() and p.name not in discovered]
    except OSError:
        return []

    def classify(p: Path) -> tuple[str, str | None, str]:
        if scanner._is_disposable_clone(p):
            lease = _janitor_lease(p)
            return ("verify-clone", lease.get("repo") or lease.get("name"),
                    "janitor lease" if lease else "agentflow-verify-* name")
        if scanner._is_linked_worktree(p, root):
            return "linked-worktree", _worktree_owner(p), ""
        if p.name in scanner._INFRA_DIRS:
            return "infra", None, ""
        if scanner.is_scratch(p.name, ignored):
            return "scratch", None, ""
        return "non-repo", None, ""

    # Oldest-modified first, so a bounded dirty probe spends itself on the
    # dirs that have sat longest - the reclaim candidates the janitor cares
    # about.
    children.sort(key=lambda p: (_safe_stat(p).st_mtime
                                 if _safe_stat(p) else 0.0))

    def probe_dirty(p: Path) -> bool | None:
        if not (p / ".git").exists():
            return None
        if (dirty_budget_s is not None
                and _time.monotonic() - t0 >= dirty_budget_s):
            return None
        return _dirty(p, git)

    out: list[ExcludedDir] = []
    nested: list[Path] = []
    for p in children:
        kind, owner, detail = classify(p)
        if kind == "infra":
            try:
                nested += [c for c in sorted(p.iterdir()) if c.is_dir()]
            except OSError:
                pass
        out.append(ExcludedDir(name=p.name, path=p, kind=kind, owner=owner,
                               age_days=round(_age_days(p, now), 1),
                               dirty=probe_dirty(p), detail=detail))
    nested.sort(key=lambda p: (_safe_stat(p).st_mtime
                               if _safe_stat(p) else 0.0))
    for p in nested:                       # children of .worktrees: linked trees
        owner = _worktree_owner(p)
        kind = "linked-worktree" if owner else "infra-child"
        out.append(ExcludedDir(name=f"{p.parent.name}/{p.name}", path=p,
                               kind=kind, owner=owner,
                               age_days=round(_age_days(p, now), 1),
                               dirty=probe_dirty(p), detail=detail))
    return out


def _safe_stat(p: Path):
    try:
        return p.stat()
    except OSError:
        return None


def excluded_line(workspace_root: Path, *, now: float | None = None) -> str | None:
    """The ``workspace-excluded-dirs`` doctor line: counts by kind over the
    workspace children discovery skips (linked worktrees, verify clones,
    scratch). Cheap - no per-dir git probe; the detailed inventory is
    ``excluded_inventory`` (the sweep artifact). None when nothing is
    excluded."""
    root = Path(workspace_root)
    discovered = {p.name for p in scanner.discover_repos(root)}
    try:
        children = [p for p in sorted(root.iterdir())
                    if p.is_dir() and p.name not in discovered]
    except OSError:
        return None
    if not children:
        return None
    kinds: dict[str, int] = {}
    for p in children:
        if scanner._is_disposable_clone(p):
            kind = "verify-clone"
        elif scanner._is_linked_worktree(p, root):
            kind = "linked-worktree"
        elif p.name in scanner._INFRA_DIRS:
            kind = "infra"
        elif scanner.is_scratch(p.name):
            kind = "scratch"
        else:
            kind = "non-repo"
        kinds[kind] = kinds.get(kind, 0) + 1
    tally = ", ".join(f"{n} {k}" for k, n in sorted(kinds.items()))
    return f"workspace-excluded-dirs: {len(children)} dirs ({tally})"


def render_excluded_inventory(rows: list[ExcludedDir], *, now=None) -> str:
    """The excluded-shape lane's markdown table - the sweep artifact's body."""
    lines = ["| Dir | Kind | Owner | Age (days) | Dirty |",
             "|---|---|---|---|---|"]
    for r in rows:
        dirty = {True: "yes", False: "no", None: "n/a"}[r.dirty]
        lines.append(f"| `{r.name}` | {r.kind} | {r.owner or '-'} | "
                     f"{r.age_days:g} | {dirty} |")
    return "\n".join(lines)


# ------------------------------------------------------------- enrollment


_VERIFY_LINE_RE = scanner._STATUS_ROW_RE  # noqa: F841  (kept for parity)
_AGENTS_VERIFY_RE = None


def _agents_verify_command(path: Path) -> str | None:
    """The repo's ``Verify command:`` line in AGENTS.md, if declared - the
    same line verify_suite.declared_suite parses (duplicated here so the
    assessment stays queue-package pure)."""
    import re
    try:
        text = (path / "AGENTS.md").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    m = re.search(r"^\s*Verify command:\s*(.+?)\s*$", text,
                  re.IGNORECASE | re.MULTILINE)
    return m.group(1) if m else None


def _git_check(path: Path) -> str | None:
    """The repo-local ``agentflow.check`` git config value, if set."""
    try:
        text = (path / ".git" / "config").read_text(
            encoding="utf-8", errors="replace")
    except OSError:
        return None
    import re
    m = re.search(r"(?m)^\s*check\s*=\s*(.+?)\s*$", text)
    return m.group(1) if m else None


_SECRET_NAMES = {".env", ".env.local", "credentials", "secrets",
                 "service-account.json", "config.ini"}


def assess_repo(repo_path: Path, *, git=None) -> dict:
    """A file-only enrollment assessment. Never executes repo code and never
    reads inside .env/credential files - their NAMES are the signal."""
    p = Path(repo_path)
    names: set[str] = set()
    try:
        names = {c.name for c in p.iterdir()}
    except OSError:
        pass
    has_pyproject = "pyproject.toml" in names
    has_pytest_ini = "pytest.ini" in names
    package_json = p / "package.json"
    test_script = None
    if package_json.is_file():
        try:
            scripts = (json.loads(package_json.read_text(encoding="utf-8"))
                       .get("scripts") or {})
            test_script = scripts.get("test")
        except (OSError, ValueError):
            pass
    has_tests = (
        (p / "tests").is_dir()
        or any(n.startswith("test_") and n.endswith(".py") for n in names)
        or test_script is not None)
    verify_line = _agents_verify_command(p) if "AGENTS.md" in names else None
    git_check = _git_check(p) if (p / ".git").exists() else None
    default_suite = "uv run pytest -q" if (has_pyproject or has_pytest_ini) else None
    verify_cmd = git_check or verify_line or default_suite
    verify_source = ("agentflow.check" if git_check else
                     "AGENTS.md Verify command" if verify_line else
                     "pyproject/pytest.ini default" if default_suite else None)
    code, log = (git or _git)(p, "log", "-1", "--format=%cI")
    return {
        "name": p.name,
        "language": ("python+js" if has_pyproject and package_json.is_file()
                     else "python" if has_pyproject or any(n.endswith(".py") for n in names)
                     else "js" if package_json.is_file() else "docs/other"),
        "has_agents_md": "AGENTS.md" in names,
        "has_direction": (p / "docs" / "DIRECTION.md").is_file(),
        "has_roadmap": (p / "docs" / "ROADMAP.md").is_file(),
        "has_tests": has_tests,
        "test_script": test_script,
        "secrets_signals": sorted(names & _SECRET_NAMES),
        "verify_command": verify_cmd,
        "verify_source": verify_source,
        "verify_resolvable": verify_cmd is not None,
        "last_commit": (log.strip() if code == 0 and log.strip() else None),
        "dirty": _dirty(p, git) if (p / ".git").exists() else None,
    }


_AGENTS_SKELETON = """\
# AGENTS.md

## Project

<one paragraph: what this repo is and who runs it>

## Commands

<build / test / lint commands an agent may run; name the suite clearly>

## Conventions

<layout, branch/commit rules, and anything an agent must never do>
"""


def enrollment_plan(repo_path: Path, *, registered: bool | None = None,
                    suite: str | None = None, git=None) -> dict:
    """The minimum missing harness contract for one repo - a PROPOSAL only.

    Returns {repo, assessment, registered, gaps, proposed}; ``gaps`` names
    each missing artifact and ``proposed`` carries its content:

    - ``verify_line``: ``Verify command: <cmd>`` for AGENTS.md when the lane
      cannot already derive one (no agentflow.check, no AGENTS line, no
      pyproject/pytest.ini default) - the repo's honest suite, never invented.
    - ``recipe``: a ``[verify.recipes.<name>]`` stanza proposing the same
      command as install config - the alternative floor.
    - ``agents_skeleton``: a starter AGENTS.md only when the repo has none.
    - ``repoman_grant``: the default scoped-to-this-repo grant row.
    - ``sandbox_needs``: the Exec grants a dispatch into this repo would need.

    ``registered`` comes from the caller's policy read (None = unknown);
    ``suite`` overrides the assessed verify command when the registration
    already carries an honest one. An enrolled repo (registered + resolvable
    verify + AGENTS.md) plans nothing - a second run is a no-op diff.
    """
    a = assess_repo(repo_path, git=git)
    cmd = suite or a["verify_command"]
    gaps, proposed = [], {}
    if registered is False:
        gaps.append("registration")
        proposed["repo_add"] = (f"agentflow repo add {a['name']} "
                                f"--suite \"{cmd or '<honest suite>'}\" --tier <tier>")
    if not a["has_agents_md"]:
        gaps.append("agents_md")
        proposed["agents_skeleton"] = _AGENTS_SKELETON
    if cmd and a["verify_source"] not in ("agentflow.check",
                                          "AGENTS.md Verify command"):
        # Resolvable only via the pyproject/pytest.ini default (or only via
        # the policy suite): pin it so the lane never regresses to not_safe.
        gaps.append("verify_command_pin")
        proposed["verify_line"] = f"Verify command: {cmd}"
        proposed["recipe"] = (f"[verify.recipes.{a['name']}]\n"
                              f"test      = [\"{cmd}\"]")
    elif cmd is None:
        gaps.append("verify_command")
        proposed["verify_line"] = ("Verify command: <the lightest honest "
                                   "command this repo supports>")
    proposed["sandbox_needs"] = ["Exec(<the repo's declared test command>)"]
    proposed["repoman_grant"] = {
        "actor": "devin-tower-repoman", "repo": a["name"],
        "actions": ["draft", "queue"],
        "note": "read/queue only - merge, deploy, secrets and force-push "
                "stay human per the enrollment gate",
    }
    return {"repo": a["name"], "assessment": a, "registered": registered,
            "gaps": gaps, "proposed": proposed,
            "enrolled": registered is True and a["verify_resolvable"]
            and a["has_agents_md"]}


# ----------------------------------------------------------- existing work


@dataclass
class RepoSweep:
    """One repo's existing-work row for the workspace sweep."""
    repo: str
    path: Path
    dirty: bool | None
    unmerged_directive_branches: list[str] = field(default_factory=list)
    worktrees: list[str] = field(default_factory=list)
    open_prs: list[str] = field(default_factory=list)


def workspace_sweep(workspace_root: Path, *, git=None, prs=None,
                    ignore=None) -> list[RepoSweep]:
    """The existing-work sweep: per discovered repo, its dirty state, the
    ``directive/*`` branches not yet merged into its default branch, its
    linked worktrees and its open PRs (when a ``prs(repo_path)`` seam is
    supplied - e.g. `gh pr list` parsed by the caller; None leaves the field
    empty). Read-only; every git read goes through the injected seam."""
    git = git or _git
    out: list[RepoSweep] = []
    for repo in scanner.discover_repos(workspace_root, ignore=ignore):
        code, branches = git(repo, "branch", "--list", "directive/*",
                             "--format=%(refname:short)")
        unmerged: list[str] = []
        if code == 0:
            for b in branches.split():
                c, out_s = git(repo, "rev-list", "--count", f"main..{b}")
                if c != 0:
                    c, out_s = git(repo, "rev-list", "--count", f"master..{b}")
                if c == 0 and (out_s.strip() or "0") != "0":
                    unmerged.append(b)
        code, wts = git(repo, "worktree", "list", "--porcelain")
        worktrees = ([line.split()[1] for line in wts.splitlines()
                      if line.startswith("worktree ")]
                     if code == 0 else [])
        row = RepoSweep(repo=repo.name, path=repo, dirty=_dirty(repo, git),
                        unmerged_directive_branches=unmerged,
                        worktrees=worktrees[1:] if len(worktrees) > 1 else [])
        if prs is not None:
            try:
                row.open_prs = list(prs(repo) or [])
            except Exception:                                            # noqa: BLE001
                row.open_prs = []
        out.append(row)
    return out


def render_sweep(rows: list[RepoSweep]) -> str:
    """The sweep's markdown table - existing work per repo at a glance."""
    lines = ["| Repo | Dirty | Unmerged directive branches | Worktrees | Open PRs |",
             "|---|---|---|---|---|"]
    for r in rows:
        dirty = {True: "yes", False: "no", None: "?"}[r.dirty]
        lines.append(f"| `{r.repo}` | {dirty} | "
                     f"{', '.join(r.unmerged_directive_branches) or '-'} | "
                     f"{len(r.worktrees)} | "
                     f"{', '.join(r.open_prs) or '-'} |")
    return "\n".join(lines)
