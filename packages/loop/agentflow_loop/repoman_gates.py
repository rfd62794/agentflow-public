"""RepoMan output gates - the deterministic pre-queue check on a RepoMan batch.

The RepoMan seat (persona `repo-manager`) drafts directives per repo; nothing
checked its output before queueing and the 2026-10-11 batch wrote straight
onto main, queued uncommitted files, duplicated queued work and cited
unsatisfiable accept gates (RepoMan_Output_Gates_Directive.md, failures a-h).
`check_batch` is the pure half of the gate: every fact the checks need arrives
on `RepoState`, gathered by repoman_gates_facts - the only module that runs
git - so the checks never spawn a process and tests build the state by hand.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import directive_lint_tree as _dlt
from agentflow_loop.directive_lint import LintContext
from agentflow_loop.directive_lint_checks import (
    _ABSOLUTE_RE, _content_lines, _PATH_EXTS, _PATH_TOKEN_RE)
from agentflow_loop.directive_lint_dispatch_checks import (
    _fenced_verification_commands)
from agentflow_loop.directive_lint_path_resolve import resolve_cited_path
from agentflow_loop.directive_lint_sandbox_checks import (
    _needs_heading_line, sandbox_needs_preflight)

REWRITERS = ("check_arcade.py",)  # tracked-file rewriters (failure c)
_WRITE_FLAG_RE = re.compile(r"(?:^|\s)--(?:write|fix|update)\b")
_UV_EXTRA_RE = re.compile(r"\buv\s+run\b[^;&|]*?--extra[=\s]+([A-Za-z0-9_.-]+)")
_DEP_FILE_RE = re.compile(r"([A-Za-z0-9_.-]+_Directive\.md)")
_DEP_WORD_RE = re.compile(r"\b(?:depends\s+on|requires|after)\b", re.IGNORECASE)
_STEP_ID_RE = re.compile(r"\bM\d+\.\d+\b|\bphase\s+\d+\b", re.IGNORECASE)
_BASELINE_RES = (
    re.compile(r"\bbaseline\b[^\d]{0,30}?(\d+)\s+(?:tests?|passed)\b",
               re.IGNORECASE),
    re.compile(r"\b(\d+)\s+(?:tests?|passed)\b[^\d]{0,20}\bbaseline\b",
               re.IGNORECASE),
)
_SECRET_PATTERNS = ("*secret*", "*token*", "*.pem", "*.key", "*credential*",
                    "*nonpub*", ".env*")
#: The queue statuses a dispatcher acts on - the "queued" of uncommitted-live.
_LIVE_STATUSES = frozenset({"Queued", "Approved"})


@dataclass(frozen=True)
class Gate:
    code: str
    severity: str                 # "error" | "warn"
    directive: str | None         # batch filename; None = batch-level finding
    message: str


@dataclass(frozen=True)
class RepoState:
    """The facts repoman_gates_facts.gather collected; the checks run no git."""
    repo: str                              # checkout dir name (preflight ctx)
    repo_root: str                         # the checkout's absolute path
    branch: str                            # checked-out branch ("" detached)
    porcelain: tuple[str, ...]             # `git status --porcelain` lines
    main_files: frozenset[str]             # every path in origin/main's tree
    remote_files: dict                     # remote branch -> docs/directives paths
    open_pr_files: dict                    # pull ref -> docs/directives paths
    live_titles: dict                      # "<ref>:<path>" -> title line
    is_isolated_worktree: bool             # .worktrees* path or split git-dir
    pyproject_text: str | None
    baseline_red_text: str | None          # docs/baseline-red.txt, None absent
    origin_main_sha: str | None            # local origin/main tip ("as of <sha>")
    # origin/<branch> the repo's live (main) worktree sits on; None when the
    # fact gatherer could not resolve it. Kept last+optional for older tests
    # and callers that build the state by hand.
    queue_ref: str | None = None


def _queue_state(text: str):
    from directive_queue_mcp import queue_block
    try:
        return queue_block.parse(text or "")
    except Exception:                                       # noqa: BLE001
        return None


def _porcelain_paths(state: RepoState) -> list[tuple[str, str]]:
    """(status, path) per porcelain line; `R  old -> new` reports the new path."""
    return [(line[:2], line[3:].split(" -> ")[-1].strip().strip('"'))
            for line in state.porcelain if len(line) >= 4]


def _title_line(text: str) -> str:
    """The directive's title: its first heading, else its first non-blank
    line. The one rule both title paths share - the batch here, live_titles
    in repoman_gates_facts - so a preamble line before the heading cannot
    give the same directive two titles and hide a duplicate."""
    lines = (text or "").splitlines()
    hit = next((l.strip() for l in lines if l.lstrip().startswith("#")), None)
    return hit if hit is not None else next(
        (l.strip() for l in lines if l.strip()), "")


def _step_ids(title: str) -> set[str]:
    return {m.group(0).lower() for m in _STEP_ID_RE.finditer(title)}


def _runner_extras(state: RepoState) -> set[str] | None:
    """Optional-dependency extras when pyproject uses dependency-groups, else
    None - the accept-wrong-runner check then does not apply."""
    if not state.pyproject_text:
        return None
    try:
        data = tomllib.loads(state.pyproject_text)
    except tomllib.TOMLDecodeError:
        return None
    if "dependency-groups" not in data:
        return None
    return set((data.get("project") or {}).get("optional-dependencies") or {})


def _sandbox_gates(state: RepoState, name: str, text: str, qs) -> list[Gate]:
    """no-sandbox-needs + exec-uncovered, delegated to sandbox_needs_preflight."""
    out: list[Gate] = []
    if _needs_heading_line(text or "") is None:
        out.append(Gate("no-sandbox-needs", "error", name,
                        "no ## Sandbox needs section - declare Exec(...)/"
                        "Read(...) grants, or `none`"))
    from directive_queue_mcp.queue_block import QueueState
    assigned = (qs.assigned_to if qs else None) or "devin"
    ctx = LintContext(workspace_root=Path(state.repo_root), repo=state.repo,
                      state=QueueState(assigned_to=assigned),
                      seams=SimpleNamespace(), dispatch=True)
    try:
        findings = sandbox_needs_preflight(
            text or "", Path("docs/directives") / name, ctx)
    except Exception as exc:                                # noqa: BLE001
        return out + [Gate("exec-uncovered", "warn", name,
                           f"preflight could not evaluate: {exc}")]
    return out + [Gate("exec-uncovered",
                       "error" if f.level == "error" else "warn",
                       name, f.message) for f in findings]


def _depends_gates(state: RepoState, name: str, text: str, qs,
                   directives: dict) -> list[Gate]:
    out: list[Gate] = []
    deps = [d.strip() for d in (qs.depends_on if qs else []) if d.strip()]
    prose_deps: set[str] = set()
    for _n, line, in_fence in _content_lines(text or ""):
        if in_fence:
            continue
        for m in _DEP_FILE_RE.finditer(line):
            if _DEP_WORD_RE.search(line[:m.start()]):
                prose_deps.add(m.group(1))
    if not deps:
        out += [Gate("depends-missing-row", "error", name,
                     f"prose names dependency {dep} but the queue block has "
                     "no | Depends on | row") for dep in sorted(prose_deps)]
    for dep in deps:
        if ":" in dep:
            continue                       # OtherRepo:file - not checkable locally
        dep = dep.split("/")[-1]
        if dep not in directives and f"docs/directives/{dep}" not in \
                state.main_files:
            out.append(Gate("depends-unknown-file", "error", name,
                            f"| Depends on | names {dep} - in neither the "
                            "batch nor origin/main docs/directives/"))
    return out


def _accept_gates(state: RepoState, name: str, text: str,
                  batch_paths: set[str]) -> list[Gate]:
    """The fenced Verification-command gates: missing paths, tracked-file
    rewriters, baseline-red commands, the wrong test runner."""
    out: list[Gate] = []
    declared = batch_paths | _dlt.declared_new_paths(text or "")
    main = sorted(state.main_files)
    red = [] if state.baseline_red_text is None else [ln.strip() for ln in
        state.baseline_red_text.splitlines()
        if ln.strip() and not ln.strip().startswith("#")]
    extras = _runner_extras(state)
    for _n, _sec, cmd in _fenced_verification_commands(text or ""):
        for m in _PATH_TOKEN_RE.finditer(cmd):
            token = m.group(1).replace("\\", "/")
            if (_ABSOLUTE_RE.match(token) or token in declared
                    or token.rsplit(".", 1)[-1].lower() not in _PATH_EXTS):
                continue
            if resolve_cited_path(token, main) is None:
                out.append(Gate("accept-path-missing", "error", name,
                                f"verification command `{cmd}` cites `{token}`"
                                " - in neither origin/main nor the batch"))
        if any(r in cmd for r in REWRITERS) or _WRITE_FLAG_RE.search(cmd):
            out.append(Gate("accept-rewrites-tracked", "error", name,
                            f"verification command `{cmd}` rewrites tracked files"))
        for sub in red:
            if sub in cmd:
                out.append(Gate("accept-baseline-red", "error", name,
                                f"verification command `{cmd}` contains `{sub}`"
                                " - red at baseline"))
        if extras is not None:
            for m in _UV_EXTRA_RE.finditer(cmd):
                if m.group(1) not in extras:
                    out.append(Gate(
                        "accept-wrong-runner", "warn", name,
                        f"`uv run --extra {m.group(1)}` but pyproject.toml uses"
                        " [dependency-groups] with no [project.optional-"
                        f"dependencies] {m.group(1)}"))
    return out


def _duplicate_gates(state: RepoState, name: str, text: str) -> list[Gate]:
    """A live directive elsewhere carrying the same roadmap step id."""
    ids = _step_ids(_title_line(text))
    if not ids:
        return []
    own = f"docs/directives/{name}"
    out: list[Gate] = []
    for key, title in state.live_titles.items():
        path = key.rpartition(":")[2]
        shared = sorted(ids & _step_ids(title)) if path != own else []
        if shared:
            out.append(Gate("duplicate-live-directive", "error", name,
                            f"step id {', '.join(shared)} already carried by "
                            f"live directive {key}"))
    return out


def _repo_gates(state: RepoState, directives: dict) -> list[Gate]:
    """on-main, live-checkout-dirty, secret-named-untracked (failures a/d/e)."""
    out: list[Gate] = []
    if (state.branch or "").lower() in ("main", "master"):
        out.append(Gate("on-main", "error", None,
                        f"the batch was authored on {state.branch} - RepoMan "
                        "output belongs on a branch"))
    batch_rel = {f"docs/directives/{n}" for n in directives}
    extras = sorted(p for _st, p in _porcelain_paths(state)
                    if p not in batch_rel)
    if extras and not state.is_isolated_worktree:
        out.append(Gate("live-checkout-dirty", "error", None,
                        "the live checkout has changes beyond the batch: "
                        + ", ".join(extras[:8])
                        + (" ..." if len(extras) > 8 else "")))
    for st, p in _porcelain_paths(state):
        if st == "??" and any(
                fnmatch(p.rsplit("/", 1)[-1].lower(), pat)
                for pat in _SECRET_PATTERNS):
            out.append(Gate("secret-named-untracked", "warn", None,
                            f"untracked file {p} names a credential artifact"))
    return out


def _uncommitted_gates(state: RepoState, name: str, qs) -> list[Gate]:
    """A queued file uncommitted, untracked or off the repo's queue ref (h)."""
    if (qs.status if qs else None) not in _LIVE_STATUSES:
        return []
    rel = f"docs/directives/{name}"
    # The queue ref a queued file must reach: the row's declared Base branch
    # when it names one - a repo whose real line is not origin/main declares
    # it (ExampleMCP queues on `dev`) - else the gathered live-worktree ref,
    # else origin/main. state.branch cannot answer this: the check may run on
    # a worktree's or feature branch, where a file living only on
    # origin/<that branch> must still flag.
    base = (qs.base_branch if qs else None) or ""
    if base:
        queue_ref = f"origin/{base}"
    elif state.queue_ref:
        queue_ref = state.queue_ref
    else:
        queue_ref = "origin/main"
    files = state.main_files | state.remote_files.get(queue_ref, frozenset())
    dirty = [st for st, p in _porcelain_paths(state) if p == rel]
    if dirty:
        what = "untracked" if dirty[0] == "??" else f"dirty ({dirty[0].strip()})"
        return [Gate("uncommitted-live", "error", name,
                     f"{rel} is queued ({qs.status}) but {what} - merge it to "
                     f"{queue_ref} before queueing")]
    if rel in files:
        return []
    carriers = sorted(b for b, paths in
                      {**state.remote_files, **state.open_pr_files}.items()
                      if rel in paths)
    where = f"; found only on {', '.join(carriers)}" if carriers else ""
    checked = queue_ref if queue_ref == "origin/main" \
        else f"{queue_ref} or origin/main"
    return [Gate("uncommitted-live", "error", name,
                 f"{rel} is queued ({qs.status}) but absent from "
                 f"{checked}{where}")]


def _baseline_gates(name: str, text: str, measured: int) -> list[Gate]:
    claimed = {int(m.group(1)) for rx in _BASELINE_RES
               for m in rx.finditer(text or "")}
    return [Gate("baseline-stale", "warn", name,
                 f"claims baseline {n} tests; --measured-count is {measured}")
            for n in sorted(claimed) if n != measured]


def check_batch(state: RepoState, directives: dict[str, str], *,
                measured_count: int | None = None,
                child: tuple | None = None) -> list[Gate]:
    """Every gate the batch fails. `directives` maps filename to text;
    `measured_count` is the suite's real baseline for baseline-stale
    (reported as skipped when absent - a skipped check says so). `child`
    is a (ChildContext, others) pair enabling the child gates; None -
    a master-level batch - leaves the output byte-identical."""
    out = _repo_gates(state, directives)
    if state.baseline_red_text is None:
        out.append(Gate("baseline-list-absent", "warn", None,
                        "docs/baseline-red.txt is absent; accept-baseline-red "
                        "was skipped"))
    if measured_count is None:
        out.append(Gate("baseline-stale", "warn", None,
                        "--measured-count not given; baseline-stale was skipped"))
    batch_paths = {f"docs/directives/{n}" for n in directives}
    for text in directives.values():
        batch_paths |= _dlt.declared_new_paths(text or "")
    for name, text in directives.items():
        qs = _queue_state(text)
        out += _sandbox_gates(state, name, text, qs)
        out += _depends_gates(state, name, text, qs, directives)
        out += _accept_gates(state, name, text, batch_paths)
        out += _duplicate_gates(state, name, text)
        out += _uncommitted_gates(state, name, qs)
        if measured_count is not None:
            out += _baseline_gates(name, text, measured_count)
    if child is not None:
        from agentflow_loop.repoman_child_gates import child_gates
        for name, text in directives.items():
            out += child_gates(child[0], child[1], name, text)
    return out
