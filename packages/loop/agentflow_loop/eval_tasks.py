"""Eval phase 2: a task format, and a harvester that builds validated tasks from merged work.

docs/superpowers/specs/2026-09-24-eval-framework.md, "Phase 2". A task is SWE-bench-shaped
(base commit, hidden tests, gold patch) and kept in `docs/evals/tasks/<id>/`:

    task.toml        id, repo, remote, base_commit, source, language, family, human_minutes,
                     suite (capability | regression), k (trials), contract (pinned |
                     gap | gap-filled - whether directive.md pins what the hidden
                     tests exercise; gap tasks are skipped by `eval run`)
    directive.md     the instruction, exactly what a run is given
    check.toml       the hidden grader: test_patch file, fail_to_pass, pass_to_pass, command
    test.patch       the tests the merged work added or changed - applied only at grading
    reference.patch  the merged non-test diff: the oracle

`agentflow eval harvest --repo <checkout> --merge <sha>` splits a merged change into its test
part and its solution part and PROVES the task before writing it, in a throwaway worktree:

    base + test.patch                 -> the fail_to_pass tests do not pass
    base + test.patch + reference x5  -> every fail_to_pass and pass_to_pass test passes,
                                         all five times (Terminal-Bench's oracle rule; a test
                                         that flickers is dropped, never kept)

A task with no fail_to_pass test left is refused: it could not tell a solved task from an
unsolved one (SWE-bench-Live's validation). Python (pytest) tasks first; TypeScript (vitest)
is phase 2b. Read-only on the source checkout: everything happens in the worktree, which is
removed again.
"""

from __future__ import annotations

import re
import shlex
import shutil
import sys
import tempfile
import tomllib
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from directive_queue_mcp import queue_block

from agentflow_loop import integrity, verify
# The contract check lives in eval_contract.py (split at the 600-line ratchet); every
# name is re-exported so `eval_tasks.<name>` callers and tests keep working unchanged.
from agentflow_loop.eval_contract import (  # noqa: F401
    CONTRACT_MIN_LITERAL, ContractReport, contract_gap, contract_section,
    _CALL_RE, _CLASS_RE, _CONTRACT_SECTION_RE, _DEF_RE, _FROM_RE, _IMPORT_RE,
    _assert_literals, _bind, _imports, _literal_pinned, _mask_literal,
    _module_of, _named, _patch_files, _resolve, _sig, _split_params,
    _str_consts, _surface,
)

TASKS_DIR = Path("docs") / "evals" / "tasks"
PYTEST = "uv run pytest -q -rA -p no:cacheprovider {files}"
ORACLE_RUNS = 5
_RA_RE = re.compile(r"^(PASSED|FAILED|ERROR|XPASS|XFAIL|SKIPPED)\s+(\S+::\S+)")
_MERGE_BRANCH_RE = re.compile(r"Merge pull request #(?P<pr>\d+) from [^/\s]+/(?P<branch>\S+)")
# Anchored via queue_block's shared helper (block_pattern): an unanchored match
# used to start at the first mention of the marker text anywhere in the file,
# including one quoted in the directive's own prose, and everything from there
# to the real end marker (real instruction text) would drop out of the
# harvested task silently. The `\n*` padding keeps this variant's own job -
# trimming the blank lines the block leaves behind - unchanged.
_QUEUE_BLOCK_RE = re.compile(
    r"\n*" + queue_block.block_pattern(queue_block.START, queue_block.END).pattern + r"\n*",
    re.DOTALL | re.MULTILINE,
)


class HarvestError(Exception):
    pass


@dataclass
class Harvest:
    id: str
    repo: str
    base_commit: str
    head_commit: str
    source: str
    language: str
    test_files: list[str]
    solution_files: list[str]
    fail_to_pass: list[str] = field(default_factory=list)
    pass_to_pass: list[str] = field(default_factory=list)
    dropped_flaky: list[str] = field(default_factory=list)
    oracle_runs: int = 0
    contract: str = ""


def parse_results(output: str) -> dict[str, str]:
    """pytest -rA's summary lines -> {test id: PASSED | FAILED | ERROR | ...}.

    The summary prints a nodeid's path part with OS separators, so on Windows it
    arrives as `tests\\test_calc.py::test_x`; normalise to pytest's canonical `/`
    form, which pytest accepts on every platform - otherwise harvested tasks are
    OS-bound to whatever machine harvested them."""
    out = {}
    for line in (output or "").splitlines():
        m = _RA_RE.match(line.strip())
        if m:
            path, sep, rest = m.group(2).partition("::")
            out[path.replace("\\", "/") + sep + rest] = m.group(1)
    return out


def _language(test_files: list[str]) -> str:
    if test_files and all(f.endswith(".py") for f in test_files):
        return "python"
    if any(f.endswith((".ts", ".tsx")) for f in test_files):
        return "typescript"
    return "unknown"


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60] or "task"


def split_commits(repo, merge: str, git) -> tuple[str, str, str]:
    """(base, head, source) for a merge commit (first parent -> second parent) or a plain
    commit (its parent -> itself)."""
    code, out = git(repo, "rev-parse", f"{merge}^1", f"{merge}^2")
    if code == 0 and len(out.split()) == 2:
        base, head = out.split()
    else:
        code, out = git(repo, "rev-parse", f"{merge}^1", merge)
        if code != 0 or len(out.split()) != 2:
            raise HarvestError(f"{merge} is not a commit with a parent")
        base, head = out.split()
    _, msg = git(repo, "log", "-1", "--format=%s", merge)
    return base, head, msg.strip()


def _changed(repo, base, head, git) -> tuple[list[str], list[str]]:
    code, out = git(repo, "diff", "--name-only", "--diff-filter=AMR", f"{base}..{head}")
    if code != 0:
        raise HarvestError(f"git diff failed: {out.strip()[:200]}")
    files = [f for f in out.splitlines() if f.strip()]
    tests = [f for f in files if integrity._is_test_file(f)]
    return tests, [f for f in files if f not in tests]


def directive_text(repo, base: str, head: str, source: str, git,
                   explicit: str | None = None) -> str:
    """The directive the merged work answered, without its queue block: `explicit` (a path in
    the repo), else the directive whose Branch row names the merged branch. The row is often
    written on main after the merge, so the checkout's HEAD is searched before the merge's
    own head. The text is read at the base when it exists there - what the run was given."""
    path = explicit
    if path is None:
        m = _MERGE_BRANCH_RE.search(source)
        if not m:
            raise HarvestError("no --directive given and the merge message names no branch")
        branch = m.group("branch")
        hits: list[str] = []
        for ref in ("HEAD", head):
            code, out = git(repo, "grep", "-l", "-F", f"| Branch | {branch} |", ref, "--",
                            "docs/directives")
            hits = [ln.split(":", 1)[1] for ln in out.splitlines() if ":" in ln] if code == 0 else []
            if hits:
                break
        if len(hits) != 1:
            raise HarvestError(f"{len(hits)} directives name branch {branch}; pass --directive")
        path = hits[0]
    for ref in (base, head, "HEAD"):
        code, text = git(repo, "show", f"{ref}:{path}")
        if code == 0:
            return _QUEUE_BLOCK_RE.sub("\n", text).rstrip() + "\n"
    raise HarvestError(f"cannot read {path}")


def _patch(repo, base, head, files, git) -> str:
    if not files:
        return ""
    code, out = git(repo, "diff", "--binary", f"{base}..{head}", "--", *files)
    if code != 0:
        raise HarvestError(f"git diff failed: {out.strip()[:200]}")
    return out if out.endswith("\n") else out + "\n"


def _apply(tree, patch_text: str, git, name: str) -> None:
    if not patch_text:
        return
    p = Path(tree) / f".agentflow-eval-{name}.patch"
    # newline="\n": on Windows a translated "\r\n" breaks git apply on empty-file headers (no ---/+++ lines)
    p.write_text(patch_text, encoding="utf-8", newline="\n")
    try:
        code, out = git(tree, "apply", "--whitespace=nowarn", str(p))
    finally:
        p.unlink(missing_ok=True)
    if code != 0:
        raise HarvestError(f"{name} patch does not apply: {out.strip()[:200]}")


# ---- the contract check (eval_contract.py - split off when this module hit the -------
# 600-line cap; every name is re-exported above, so callers and tests are unchanged) ----


def _set_contract(task_toml: Path, status: str) -> None:
    text = Path(task_toml).read_text(encoding="utf-8")
    line = f"contract = {_q(status)}"
    if re.search(r"(?m)^contract\s*=", text):
        text = re.sub(r"(?m)^contract\s*=.*$", line, text, count=1)
    else:
        text = text.rstrip("\n") + "\n" + line + "\n"
    Path(task_toml).write_text(text, encoding="utf-8", newline="\n")


def annotate(task_dir: Path, fill: bool = False) -> str | None:
    """Score one task's directive.md against its hidden tests and write the verdict
    to `contract` in task.toml: `pinned` (the directive names the exercised
    surface), `gap` (it does not), or `gap-filled` (a `## Contract` section carries
    it). `fill` rewrites directive.md - the only path that changes task text.
    Returns the status, or None when the task's files are unreadable."""
    task_dir = Path(task_dir)
    try:
        directive = (task_dir / "directive.md").read_text(encoding="utf-8")
        test_patch = (task_dir / "test.patch").read_text(encoding="utf-8")
        reference = (task_dir / "reference.patch").read_text(encoding="utf-8")
    except OSError:
        return None
    if fill:
        bare = _CONTRACT_SECTION_RE.sub("", directive).rstrip() + "\n"
        rep = contract_gap(test_patch, bare, reference)
        if rep.gap:
            directive = bare.rstrip() + "\n\n" + contract_section(
                rep, _surface(reference)[0], test_patch)
            (task_dir / "directive.md").write_text(
                directive if directive.endswith("\n") else directive + "\n",
                encoding="utf-8", newline="\n")
            status = "gap-filled"
        else:
            status = "gap-filled" if "## Contract" in directive else "pinned"
    else:
        rep = contract_gap(test_patch, directive, reference)
        status = ("gap" if rep.gap
                  else "gap-filled" if "## Contract" in directive else "pinned")
    _set_contract(task_dir / "task.toml", status)
    return status


def recheck(tasks_dir: Path, fill: bool = False, say=print) -> int:
    """Annotate every task under tasks_dir (`eval harvest --recheck`); `fill` also
    writes the `## Contract` section into gap directives."""
    rows = []
    for d in sorted(Path(tasks_dir).glob("*/task.toml")):
        rows.append((d.parent.name, annotate(d.parent, fill=fill) or "unrated"))
    if not rows:
        say("no eval tasks found")
        return 1
    for name, status in rows:
        say(f"{name:45} {status}")
    counts = Counter(status for _, status in rows)
    say(" ".join(f"{k}={counts[k]}" for k in ("pinned", "gap-filled", "gap", "unrated")
                 if counts.get(k)))
    return 0


def harvest(repo, merge: str, *, task_id: str | None = None, directive: str | None = None,
            command: str = PYTEST, runs: int = ORACLE_RUNS, seams=None,
            timeout: int = 1800, fill_contracts: bool = False) -> tuple[Harvest, dict[str, str]]:
    """Build and validate one task. Returns (the Harvest, {filename: text} to write)."""
    seams = seams or verify.default_seams()
    git, run = seams.git, seams.run
    repo = Path(repo)
    base, head, source = split_commits(repo, merge, git)
    tests, solution = _changed(repo, base, head, git)
    if not tests:
        raise HarvestError("the change adds or edits no test file: nothing can grade it")
    if not solution:
        raise HarvestError("the change touches tests only: there is nothing to solve")
    language = _language(tests)
    if language != "python":
        raise HarvestError(f"{language} tasks are phase 2b (vitest); python only for now")
    text = directive_text(repo, base, head, source, git, directive)
    title = next((ln.lstrip("# ").strip() for ln in text.splitlines() if ln.startswith("#")), "")
    m = _MERGE_BRANCH_RE.search(source)
    default_id = (_slug(re.sub(r"^directive/(agentflow-|rfdgamestudio-)?|-directive$", "",
                               m.group("branch"))) if m else _slug(title or source))
    h = Harvest(id=task_id or default_id, repo=Path(repo).resolve().name, base_commit=base,
                head_commit=head, source=source, language=language, test_files=tests,
                solution_files=solution)
    test_patch = _patch(repo, base, head, tests, git)
    reference = _patch(repo, base, head, solution, git)
    cmd = command.format(files=" ".join(shlex.quote(f) for f in tests))

    # Next to the repo, never under TMPDIR: a dispatched env splits pytest's
    # basetemp (outside the checkout) from TMPDIR (.devin-scratch inside it),
    # and the worktree's .git resolution cannot cross that boundary.
    tree = Path(tempfile.mkdtemp(prefix="agentflow-eval-",
                                 dir=Path(repo).resolve().parent))
    code, out = git(repo, "worktree", "add", "--detach", "-f", str(tree), base)
    if code != 0:
        raise HarvestError(f"could not create a worktree: {out.strip()[:200]}")
    prepare, cleanup = getattr(seams, "prepare", None), getattr(seams, "cleanup", None)
    try:
        if prepare is not None:
            prepare(repo, tree)
        _apply(tree, test_patch, git, "test")
        _, before_out = run(cmd, tree, timeout)
        before = parse_results(before_out)
        _apply(tree, reference, git, "reference")
        seen: list[dict[str, str]] = []
        for _ in range(runs):
            _, out = run(cmd, tree, timeout)
            seen.append(parse_results(out))
        h.oracle_runs = runs
    finally:
        if cleanup is not None:
            cleanup(tree)
        code, out = git(repo, "worktree", "remove", "--force", str(tree))
        git(repo, "worktree", "prune")
        # `worktree remove`'s return code was never checked and `prune` only clears
        # git's own metadata - a failed remove left the whole directory on disk,
        # unlogged. Say so and take it down directly.
        if code != 0 or tree.exists():
            print(f"eval: worktree remove left {tree} behind ({out.strip()[:200]}); "
                  f"removing directly", file=sys.stderr)
            shutil.rmtree(tree, ignore_errors=True)

    ids = sorted(set().union(*seen)) if seen else []
    for test in ids:
        results = [s.get(test) for s in seen]
        if not all(r == "PASSED" for r in results):
            if any(r == "PASSED" for r in results):
                h.dropped_flaky.append(test)          # passed some runs: never trusted
            continue
        (h.pass_to_pass if before.get(test) == "PASSED" else h.fail_to_pass).append(test)
    if not h.fail_to_pass:
        raise HarvestError("no test fails before the change and passes after it (x"
                           f"{runs}): the task could not tell solved from unsolved")
    rep = contract_gap(test_patch, text, reference)
    if not rep.gap:
        h.contract = "pinned"
    elif fill_contracts:
        text = text.rstrip() + "\n\n" + contract_section(
            rep, _surface(reference)[0], test_patch)
        h.contract = "gap-filled"
    else:
        h.contract = "gap"
    return h, _files(h, text, test_patch, reference, command)


def _toml_list(items) -> str:
    return "[" + ", ".join(_q(i) for i in items) + "]"


def _q(value: str) -> str:
    return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _files(h: Harvest, text: str, test_patch: str, reference: str, command: str) -> dict:
    created = datetime.now(timezone.utc).isoformat(timespec="seconds")
    task = "\n".join([
        f"id = {_q(h.id)}", f"repo = {_q(h.repo)}", f"base_commit = {_q(h.base_commit)}",
        f"head_commit = {_q(h.head_commit)}", f"source = {_q(h.source)}",
        f"language = {_q(h.language)}", 'family = ""', "human_minutes = 0",
        'suite = "capability"', "k = 3", f"contract = {_q(h.contract)}",
        f"created = {_q(created)}", ""])
    check = "\n".join([
        "# The hidden grader. A run never sees this file or test.patch.",
        'test_patch = "test.patch"', f"command = {_q(command)}",
        f"test_files = {_toml_list(h.test_files)}",
        f"fail_to_pass = {_toml_list(h.fail_to_pass)}",
        f"pass_to_pass = {_toml_list(h.pass_to_pass)}",
        f"oracle_runs = {h.oracle_runs}",
        f"dropped_flaky = {_toml_list(h.dropped_flaky)}", ""])
    return {"task.toml": task, "directive.md": text, "check.toml": check,
            "test.patch": test_patch, "reference.patch": reference}


def write(out_dir: Path, h: Harvest, files: dict[str, str]) -> Path:
    where = Path(out_dir) / h.id
    if where.exists():
        raise HarvestError(f"{where} already exists: pick another --id")
    where.mkdir(parents=True)
    for name, text in files.items():
        (where / name).write_text(text, encoding="utf-8", newline="\n")
    return where


def load(task_dir: Path) -> dict:
    """A task's task.toml and check.toml together - what the phase-3 runner reads."""
    task_dir = Path(task_dir)
    with open(task_dir / "task.toml", "rb") as fh:
        task = tomllib.load(fh)
    with open(task_dir / "check.toml", "rb") as fh:
        task["check"] = tomllib.load(fh)
    task["directive"] = (task_dir / "directive.md").read_text(encoding="utf-8")
    task["role"] = task.get("role") or "feature"     # role-suite tag; absent = "feature"
    return task


def listing(tasks_dir: Path) -> list[dict]:
    out = []
    for d in sorted(Path(tasks_dir).glob("*/task.toml")):
        try:
            t = load(d.parent)
        except (OSError, tomllib.TOMLDecodeError):
            continue
        out.append({"id": t["id"], "repo": t["repo"], "suite": t.get("suite", ""),
                    "family": t.get("family", ""), "contract": t.get("contract", ""),
                    "f2p": len(t["check"].get("fail_to_pass", [])),
                    "p2p": len(t["check"].get("pass_to_pass", []))})
    return out


def main_harvest(args) -> int:
    from agentflow_loop.config import REPO_ROOT
    tasks_dir = Path(args.out) if args.out else Path(REPO_ROOT) / TASKS_DIR
    if getattr(args, "recheck", False):
        return recheck(tasks_dir, fill=getattr(args, "fill_contracts", False))
    if not args.repo or not args.merge:
        print("harvest needs --repo and --merge (or --recheck to re-score existing tasks)")
        return 2
    try:
        h, files = harvest(args.repo, args.merge, task_id=args.id, directive=args.directive,
                           command=args.command, runs=args.runs,
                           fill_contracts=getattr(args, "fill_contracts", False))
    except HarvestError as exc:
        print(f"not harvested: {exc}")
        return 1
    if args.dry_run:
        print(f"{h.id}: {len(h.fail_to_pass)} fail_to_pass, {len(h.pass_to_pass)} "
              f"pass_to_pass, {len(h.dropped_flaky)} flaky dropped, contract {h.contract} "
              "(dry run, nothing written)")
        return 0
    where = write(tasks_dir, h, files)
    print(f"harvested {where}: {len(h.fail_to_pass)} fail_to_pass, {len(h.pass_to_pass)} "
          f"pass_to_pass, oracle passed {h.oracle_runs}/{h.oracle_runs}, contract {h.contract}"
          + (f", {len(h.dropped_flaky)} flaky test(s) dropped" if h.dropped_flaky else "")
          + (" - rerun with --fill-contracts to pin the exercised surface in directive.md"
             if h.contract == "gap" else ""))
    return 0


def main_tasks(args) -> int:
    from agentflow_loop.config import REPO_ROOT
    rows = listing(Path(args.out) if getattr(args, "out", None) else Path(REPO_ROOT) / TASKS_DIR)
    if not rows:
        print("no eval tasks yet - `agentflow eval harvest --repo <checkout> --merge <sha>`")
        return 0
    for r in rows:
        print(f"{r['id']:40} {r['repo']:16} {r['suite']:11} {r['contract'] or '-':10} "
              f"f2p={r['f2p']} p2p={r['p2p']}")
    return 0
