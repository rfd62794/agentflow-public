"""The repo dirt classifier: name each tracked checkout's uncommitted work.

Repo_Dirt_Classifier_Directive (Robert, 2026-11-17): a dirty checkout was
invisible until it blocked a queue push, and even then nothing said WHAT the
dirt was - agent leftover, queue churn, scratch or live work - or whether the
same change had already landed elsewhere. The overseer hand-triaged two live
cases that day (ExampleScraper's orphaned parsing fix, committed after
scoped tests passed; sample_project's five files of stale
queue-bookkeeping churn, committed after the staged diff proved it duplicated
state already on the remote). This module automates that triage: every dirty
or blocked repo gets a type, a verdict and the evidence behind it.

Report-only by construction: nothing here writes to a repo. Resolution stays
a human/overseer act under resolve-before-abandon (CONVENTIONS.md
"Uncommitted work", docs/DELEGATION.md section 4) - the line tells them the
type and the recommendation, they make the move.

Surfaces:

    state_tags(repo)       the flush's blocker vocabulary - {mid-rebase,
                           dirty, diverged, unreachable} - kept here so
                           Queue_Push_Flush_Skips_Unpushable_Repos lazy-imports
                           one implementation instead of forking it
    classify_repo(repo)    RepoDirt for one checkout (None when clean and
                           unblocked)
    scan(settings)         every repo the queue/doctor set enumerates, plus
                           pending-push paths discover_repos cannot see

The settings-facing digest surface - scan_summary (the levels.json record
the flow level writes), doctor_checks (replayed rows - doctor never pays
the scan) and report_lines (the `agentflow dirt` text) - lives in
dirt_report.py; this module stops at the classifier core and the scan.

Types: queue-churn (diffs confined to docs/directives/* queue blocks),
agent-code (source/test paths), scratch (untracked-only), mixed/unknown.
Verdicts: active (fresh dirt - leave it alone), commit-candidate (coherent,
not provably landed), redundant (already on a ref, or the queue block
re-writes HEAD's state), needs-human (secrets-looking paths, mid-operation,
unreachable, or anything the classifier cannot type).
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from agentflow_core.domain import queue_state

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

#: One git call's bound - the classifier reports, it never stalls a beat.
GIT_TIMEOUT_S = 30
#: A dirty path touched inside the hour reads as plausibly live work: the
#: verdict is `active`, the recommendation is leave it alone.
ACTIVE_MTIME_S = 3600.0
#: Past this many changed paths the landed check is partial - the verdict says
#: so instead of pretending the whole diff was proven.
DUP_CHECK_MAX_PATHS = 25

_QUEUE_DIRS = ("docs/directives/", "directives/")

#: A path shaped like a credential store: the verdict is needs-human no matter
#: what else the classifier can prove - resolve-before-abandon means eyes, not
#: a commit, on something that may be a secret.
_SECRET_RE = re.compile(
    r"(^|/)\.env($|\.)|(^|/)[^/]*(secret|credential|password)[^/]*$"
    r"|\.(pem|p12|pfx|key)$|(^|/)(id_rsa|id_ed25519|\.netrc|\.npmrc)$",
    re.IGNORECASE)


@dataclass(frozen=True)
class RepoDirt:
    """One checkout's dirt verdict. `evidence` is the report line's tail -
    the provenance a human needs to trust or second-guess the verdict."""
    repo: str
    path: Path
    tags: tuple[str, ...]       # dirty/diverged/unreachable/mid-<op>
    dirt_type: str              # queue-churn | agent-code | scratch | mixed | unknown | clean
    verdict: str                # active | commit-candidate | redundant | needs-human
    evidence: str


def _git(repo: Path, *args, input: str | None = None) -> tuple[int, str]:
    """(returncode, stdout on success / stderr on failure - a warning never
    becomes content); (-1, "") when git cannot start or outlives its bound.
    Unstripped: a leading space is data in ` M <path>` porcelain records.
    --no-optional-locks: a plain `git status` rewrites .git/index under
    index.lock on ~40 LIVE checkouts - report-only means no writes at all.
    encoding="utf-8": text=True alone decodes with the locale codepage (cp1252
    on Windows) - mojibake vs the UTF-8 working-tree read, or a
    UnicodeDecodeError (same fix as repoman_gates_facts._git)."""
    stdin = {} if input is not None else {"stdin": subprocess.DEVNULL}
    try:
        r = subprocess.run(["git", "--no-optional-locks", "-C", str(repo),
                            *map(str, args)], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", input=input,
                           timeout=GIT_TIMEOUT_S, creationflags=_NO_WINDOW,
                           check=False, **stdin)
    except (OSError, subprocess.TimeoutExpired):
        return -1, ""
    return r.returncode, ((r.stdout or "") if r.returncode == 0
                          else (r.stderr or r.stdout or ""))


def _wt_text(repo: Path, rel: str) -> str | None:
    """A working-tree file decoded exactly like `_git` decodes `git show` -
    UTF-8 with replacement - so the two sides of a compare agree byte-for-
    byte on every platform. None when unreadable (deleted, a directory)."""
    try:
        return (repo / rel).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _porcelain(text: str) -> list[tuple[str, str, str]]:
    """(index, worktree, path) per `git status --porcelain=v1 -z` record.
    A rename/copy reports its NEW path; the record after it is the old name."""
    out: list[tuple[str, str, str]] = []
    toks = text.split("\0")
    i = 0
    while i < len(toks):
        rec = toks[i]
        i += 1
        if len(rec) < 4:
            continue
        code, path = rec[:2], rec[3:]
        out.append((code[0], code[1], path))
        if code[0] in "RC" or code[1] in "RC":
            i += 1                      # consume the source-name record
    return out


_MID_MARKERS = (("rebase-merge", "mid-rebase"), ("rebase-apply", "mid-rebase"),
                ("MERGE_HEAD", "mid-merge"),
                ("CHERRY_PICK_HEAD", "mid-cherry-pick"))


def _mid_state(repo: Path, git) -> str | None:
    """The mid-flight operation's tag (mid-rebase / mid-merge /
    mid-cherry-pick), None when nothing is in flight. classify_repo reports
    the precise tag; state_tags folds all three into the flush's single
    `mid-rebase`. Marker files sit under the repo's own gitdir:
    checked without a subprocess for a plain `.git/` (discover_repos already
    skips linked worktrees, whose markers live elsewhere); the rev-parse
    fallback covers a `.git` file pointing somewhere unusual."""
    gitdir = repo / ".git"
    if not gitdir.is_dir():
        code, out = git(repo, "rev-parse", "--absolute-git-dir")
        if code != 0 or not out.strip():
            return None
        gitdir = Path(out.splitlines()[0].strip())
    try:
        return next((tag for m, tag in _MID_MARKERS if (gitdir / m).exists()),
                    None)
    except OSError:
        return None


def _divergence(repo: Path, git) -> tuple[int | None, int | None]:
    """(ahead, behind) of HEAD vs its upstream from last-fetched refs;
    (None, None) when @{u} does not resolve - the classifier never fetches."""
    code, out = git(repo, "rev-list", "--left-right", "--count", "HEAD...@{u}")
    parts = out.split()
    if code != 0 or len(parts) != 2 or not all(p.isdigit() for p in parts):
        return None, None
    return int(parts[0]), int(parts[1])


def state_tags(repo: Path, *, git=None) -> frozenset[str]:
    """The flush's blocker tags for one checkout: a subset of {mid-rebase,
    dirty, diverged, unreachable}. `unreachable` covers a missing path and a
    repo git cannot read; a merge/cherry-pick in flight reads `mid-rebase`
    here, as the flush directive defines it."""
    git = git or _git
    if not repo.is_dir():
        return frozenset({"unreachable"})
    code, out = git(repo, "status", "--porcelain=v1", "-z",
                    "--untracked-files=normal")
    if code != 0:
        return frozenset({"unreachable"})
    tags: set[str] = {"mid-rebase"} if _mid_state(repo, git) else set()
    if _porcelain(out):
        tags.add("dirty")
    ahead, behind = _divergence(repo, git)
    if ahead and behind:
        tags.add("diverged")
    return frozenset(tags)


def _fmt_age(seconds: float) -> str:
    s = max(int(seconds), 0)
    if s < 120:
        return f"{s}s"
    if s < 7200:
        return f"{s // 60}m"
    if s < 172800:
        return f"{s // 3600}h"
    return f"{s // 86400}d"


def _is_queue_path(rel: str) -> bool:
    return rel.startswith(_QUEUE_DIRS)


def _is_source_path(rel: str) -> bool:
    """A code/test path: outside the directive dirs, outside docs/, not a
    markdown file. Deliberately narrow - an ambiguous file makes the repo
    mixed, and mixed escalates to needs-human rather than committing blind."""
    return (not _is_queue_path(rel) and not rel.startswith("docs/")
            and not rel.lower().endswith(".md"))


def _outside_queue_block(text: str) -> str:
    """The text with the <!-- queue:start -->...<!-- queue:end --> span dropped -
    the same comparison branch_sync._outside_queue_block makes, kept local so
    the classifier never imports the queue package's git-running half for one
    regex."""
    match = queue_state._BLOCK_RE.search(text or "")
    return (text[:match.start()] + text[match.end():]) if match else (text or "")


def _block_confined(repo: Path, path: str, git) -> bool:
    """True when the path's worktree-vs-HEAD difference lives entirely inside
    the queue block (status rows, log lines, table cells the queue writes)."""
    code, head = git(repo, "show", f"HEAD:{path}")
    if code != 0:
        return False                    # no HEAD copy: new file, or no HEAD yet
    wt = _wt_text(repo, path)
    if wt is None:
        return False                    # deleted in the worktree
    return _outside_queue_block(head) == _outside_queue_block(wt)


def _dirt_type(repo: Path, tracked: list, untracked: list, git) -> str:
    """The named kind: queue-churn, agent-code, scratch, or mixed/unknown.
    Untracked entries do not downgrade a tracked-set classification - they are
    noted in the evidence instead (a .claude/ dir beside real edits is noise,
    not a different kind of dirt)."""
    if not tracked:
        return "scratch"
    paths = [p for _, _, p in tracked]
    if all(_is_queue_path(p) for p in paths):
        if all(_block_confined(repo, p, git) for p in paths):
            return "queue-churn"
        return "mixed"                  # directive-body edits are not churn
    if all(_is_source_path(p) for p in paths):
        return "agent-code"
    return "mixed"


def _queue_verdict(repo: Path, paths: list, git) -> tuple[str, str]:
    """commit-candidate when any directive's PARSED queue state differs from
    HEAD's (a real status/log transition is staged); redundant when the rewrite
    reproduces HEAD's state - whitespace churn inside the block is not work."""
    changed = []
    for p in paths[:DUP_CHECK_MAX_PATHS]:
        code, head = git(repo, "show", f"HEAD:{p}")
        head_state = queue_state.parse(head) if code == 0 else None
        wt = _wt_text(repo, p)
        wt_state = queue_state.parse(wt) if wt is not None else None
        if head_state != wt_state:
            changed.append(p)
    if changed:
        sample = ", ".join(changed[:3])
        if len(changed) > 3:
            sample += f" +{len(changed) - 3}"
        return "commit-candidate", f"queue transition in {sample}"
    return "redundant", "queue block re-writes HEAD state"


#: Tips one landed check compares against - a cap so a repo with hundreds of
#: remote branches stays one bounded cat-file call per path.
MAX_TIPS = 200
#: The tips a DELETION may cite: where this checkout's work is meant to go.
_DELETE_REFS = ("@{u}", "origin/HEAD", "origin/main")


def _tips(repo: Path, git) -> list[str]:
    """Commit shas of every local and remote-tracking branch tip (refs/stash
    and tags excluded - neither is somewhere the work has landed)."""
    code, out = git(repo, "for-each-ref", "--format=%(objectname)",
                    "refs/heads", "refs/remotes")
    return sorted(set(out.split()))[:MAX_TIPS] if code == 0 else []


def _blobs(repo: Path, specs: list[str], git) -> dict[str, str] | None:
    """{"<rev>:<path>": blob sha} for each spec that names a blob - one
    `cat-file --batch-check` for the lot; None when git cannot answer."""
    if any("\n" in s for s in specs):
        return None
    code, out = git(repo, "cat-file", "--batch-check=%(objectname) %(objecttype)",
                    input="".join(f"{s}\n" for s in specs))
    lines = out.splitlines()
    if code != 0 or len(lines) != len(specs):
        return None
    return {s: ln.split()[0] for s, ln in zip(specs, lines)
            if ln.endswith(" blob") and len(ln.split()) == 2}


def _deletion_landed(repo: Path, path: str, git) -> bool | None:
    """True when upstream / origin's default tip lacks `path` while its merge
    base with HEAD still had it - the deletion happened over there. A tip
    that never had the file (a branch-added file) proves nothing."""
    resolved = False
    for ref in _DELETE_REFS:
        code, tip = git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
        if code != 0 or not tip.strip():
            continue
        resolved, tip = True, tip.split()[0]
        code, base = git(repo, "merge-base", "HEAD", tip)
        base = base.split()[0] if code == 0 and base.strip() else ""
        got = _blobs(repo, [f"{tip}:{path}", f"{base}:{path}"], git) if base else None
        if got is not None and f"{base}:{path}" in got and f"{tip}:{path}" not in got:
            return True
    return False if resolved else None


def _landed(repo: Path, entry: tuple, tips: list[str], git) -> bool | None:
    """True when the worktree's end-state for the entry's path already sits AT
    THAT PATH on a branch/remote tip - discarding the local edit then loses
    nothing. A blob merely somewhere in history is not enough: an uncommitted
    revert to v1 matches v1's old commit, a staged `git mv` matches the old
    path's blob, and both are unique work. Renames/copies/adds are never
    landed. None when git cannot answer - unverifiable is never redundant."""
    x, y, path = entry
    if x in "RCA" or y in "RCA":
        return False
    try:
        full = repo / path
        if not full.exists():
            return _deletion_landed(repo, path, git)
        if full.is_dir():               # submodule/subdir entry: unverifiable
            return None
        code, sha = git(repo, "hash-object", "--", path)
        sha = sha.strip()
        if code != 0 or not sha:
            return None
        got = _blobs(repo, [f"HEAD:{path}"] + [f"{t}:{path}" for t in tips], git)
        if got is None or got.get(f"HEAD:{path}") == sha:
            return None                 # mode/stat-only change: a blob proves nothing
        return any(got.get(f"{t}:{path}") == sha for t in tips)
    except OSError:
        return None


def _code_verdict(repo: Path, tracked: list, git) -> tuple[str, str]:
    """redundant when every changed path's end-state is already on a tip;
    commit-candidate otherwise, naming the unlanded paths as evidence."""
    checked = tracked[:DUP_CHECK_MAX_PATHS]
    tips = _tips(repo, git)
    landed, open_paths = 0, []
    for entry in checked:
        if _landed(repo, entry, tips, git):
            landed += 1
        else:
            open_paths.append(entry[2])
    if open_paths:
        sample = ", ".join(open_paths[:3])
        if len(open_paths) > 3:
            sample += f" +{len(open_paths) - 3}"
        return "commit-candidate", f"not on any ref: {sample}"
    if len(tracked) > DUP_CHECK_MAX_PATHS:
        return ("commit-candidate",
                f"landed-check partial ({landed}/{len(tracked)} proven)")
    return "redundant", f"all {landed} path(s) already on a ref"


def _iso_ts(value) -> float | None:
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except (TypeError, ValueError):
        return None


def _run_evidence(repo_name: str, runs, alive, now: float) -> str:
    """Run-record provenance for the report line. A live queue dispatch works
    in its own worktree, so it CANNOT be the hand behind checkout dirt - the
    line says so instead of letting a live run read as an owner."""
    if runs is None:
        return ""
    try:
        records = runs() or {}
    except Exception:                                                  # noqa: BLE001
        return ""
    live, newest, newest_t = [], None, 0.0
    for (rname, fname), rec in records.items():
        if str(rname) != repo_name.lower() or not isinstance(rec, dict):
            continue
        if alive is not None and alive(rec):
            live.append(f"{fname}({rec.get('agent', '?')})")
        ts = _iso_ts(rec.get("started"))
        if ts is not None and ts > newest_t:
            newest, newest_t = fname, ts
    if live:
        return "run " + "+".join(sorted(live)) + " live (worktree - not this dirt)"
    if newest:
        return f"last run {newest} {_fmt_age(now - newest_t)} ago"
    return ""


def _fresh_seconds(repo: Path, entries: list, now: float) -> float | None:
    """Age of the newest touched path - the mtime window a still-working hand
    would sit inside."""
    newest = 0.0
    for _, _, rel in entries:
        try:
            newest = max(newest, os.stat(repo / rel).st_mtime)
        except OSError:
            continue
    return now - newest if newest else None


def _reflog_age(repo: Path, git, now: float) -> float | None:
    """Age of HEAD's newest reflog entry - recent branch movement is context
    for whether the checkout is mid-work."""
    code, out = git(repo, "reflog", "show", "-1", "--format=%ct")
    if code != 0:
        return None
    try:
        return now - float(out.splitlines()[0].strip())
    except (ValueError, IndexError):
        return None


def classify_repo(repo: Path, *, git=None, runs=None, alive=None,
                  now: float | None = None) -> RepoDirt | None:
    """The dirt verdict for one checkout; None when the tree is clean and the
    repo carries no blocker tag. Clean-and-diverged is routine queue traffic
    (the push lane resolves it), so it reports no line on its own; the tag
    still rides as evidence on a dirty repo's line."""
    git = git or _git
    now = time.time() if now is None else now
    if not repo.is_dir():
        return RepoDirt(repo.name, repo, ("unreachable",), "unknown",
                        "needs-human", "path missing")
    code, out = git(repo, "status", "--porcelain=v1", "-z",
                    "--untracked-files=normal")
    if code != 0:
        return RepoDirt(repo.name, repo, ("unreachable",), "unknown",
                        "needs-human", f"git status failed: {out[:80] or '?'}")
    entries = _porcelain(out)
    mid = _mid_state(repo, git)
    tags: set[str] = {mid} if mid else set()
    if not entries:
        # Clean tree: the only reportable state is a mid-operation marker -
        # clean+diverged is routine queue traffic and reports no line, so the
        # rev-list/reflog calls only run on repos with actual dirt.
        if not mid:
            return None
        return RepoDirt(repo.name, repo, tuple(sorted(tags)), "clean",
                        "needs-human", f"clean tree, {mid}")
    tags.add("dirty")
    ahead, behind = _divergence(repo, git)
    div = f"ahead {ahead}/behind {behind}" if (ahead or behind) else ""
    if ahead and behind:
        tags.add("diverged")
    tracked = [e for e in entries if e[0] != "?"]
    untracked = [e[2] for e in entries if e[0] == "?"]
    paths = [p for _, _, p in tracked]
    dirt_type = _dirt_type(repo, tracked, untracked, git)
    fresh = _fresh_seconds(repo, entries, now)

    secrets = [p for p in paths + untracked if _SECRET_RE.search(p)]
    if mid:
        verdict, why = "needs-human", "operation in flight"
    elif secrets:
        shown = ", ".join(secrets[:3])
        if len(secrets) > 3:
            shown += f" +{len(secrets) - 3}"
        verdict, why = "needs-human", f"secret-looking: {shown}"
    elif fresh is not None and fresh <= ACTIVE_MTIME_S:
        verdict, why = "active", "fresh dirt - plausibly live work"
    elif dirt_type == "queue-churn":
        verdict, why = _queue_verdict(repo, paths, git)
    elif dirt_type == "agent-code":
        verdict, why = _code_verdict(repo, tracked, git)
    elif dirt_type == "scratch":
        verdict, why = "needs-human", "untracked only"
    else:
        verdict, why = "needs-human", "mixed/unknown dirt"

    bits = [why]
    blockers = sorted(t for t in tags if t != "dirty")
    if blockers:
        bits.append("/".join(blockers))
    if div:
        bits.append(div)
    sample_src = paths if paths else untracked
    shown = ", ".join(sample_src[:4])
    if len(sample_src) > 4:
        shown += f" +{len(sample_src) - 4}"
    if shown:
        bits.append(shown)
    if untracked and paths:
        bits.append(f"+{len(untracked)} untracked")
    if fresh is not None:
        bits.append(f"newest {_fmt_age(fresh)}")
    ref_age = _reflog_age(repo, git, now)
    if ref_age is not None:
        bits.append(f"reflog {_fmt_age(ref_age)}")
    run_ev = _run_evidence(repo.name, runs, alive, now)
    if run_ev:
        bits.append(run_ev)
    return RepoDirt(repo.name, repo, tuple(sorted(tags)), dirt_type, verdict,
                    "; ".join(b for b in bits if b)[:240])


def _default_runs():
    """The real runs.jsonl seam pair: (records reader, record_alive)."""
    try:
        from directive_queue_mcp import runner
        return runner.last_runs, runner.record_alive
    except Exception:                                                  # noqa: BLE001
        return (lambda: {}), (lambda rec: False)


def _default_pending() -> list[str]:
    try:
        from directive_queue_mcp import store as queue_store
        return list(queue_store.pending_repos())
    except Exception:                                                  # noqa: BLE001
        return []


def _repo_paths(settings, *, pending=None) -> list[Path]:
    """The queue/doctor repo set (scanner.discover_repos) plus pending-push
    paths it cannot see - a dead pending path is exactly the `unreachable`
    repo the flush needs named."""
    try:
        from directive_queue_mcp import scanner
        paths = list(scanner.discover_repos(Path(settings.workspace)))
    except Exception:                                                  # noqa: BLE001
        paths = []
    pend = pending() if pending is not None else _default_pending()
    norm = lambda p: os.path.normcase(os.path.normpath(str(p)))        # noqa: E731
    known = {norm(p) for p in paths}
    paths += [Path(p) for p in pend if norm(p) not in known]
    return paths


def scan(settings, *, git=None, budget_s=None, repos=None, pending=None,
         runs=None, alive=None, workers=8) -> tuple[list[RepoDirt], dict]:
    """(rows, meta) over every tracked checkout. meta is {"checked", "total",
    "partial", "elapsed_s"} - a budget cut names itself instead of silently
    reporting a subset.

    Per-repo work is independent subprocess I/O - one git call dominates the
    wall clock on Windows, where a spawn costs ~300ms. A bounded thread pool
    (everything it touches is read-only and per-repo) is what keeps a
    ~40-repo workspace inside the flow step's own bound. runs() is resolved
    once for the whole scan rather than re-parsing runs.jsonl per repo."""
    t0 = time.monotonic()
    git = git or _git
    if runs is None or alive is None:
        runs_def, alive_def = _default_runs()
        runs = runs if runs is not None else runs_def
        alive = alive if alive is not None else alive_def
    paths = list(repos) if repos is not None else _repo_paths(settings,
                                                            pending=pending)
    try:
        records = runs() or {}
    except Exception:                                                  # noqa: BLE001
        records = {}

    def one(repo: Path) -> RepoDirt | None:
        try:
            return classify_repo(repo, git=git, runs=lambda: records,
                                 alive=alive)
        except Exception as exc:                                       # noqa: BLE001
            return RepoDirt(repo.name, repo, (), "unknown", "needs-human",
                            f"classifier error: {type(exc).__name__}")

    rows: list[RepoDirt] = []
    checked = 0
    width = max(int(workers), 1)
    with ThreadPoolExecutor(max_workers=width) as pool:
        while checked < len(paths):
            if budget_s is not None and time.monotonic() - t0 > budget_s:
                break
            chunk = paths[checked:checked + width]
            for repo, fut in zip(chunk, [pool.submit(one, r) for r in chunk]):
                row = fut.result()
                if row is not None:
                    rows.append(row)
            checked += len(chunk)
    meta = {"checked": checked, "total": len(paths),
            "partial": checked < len(paths),
            "elapsed_s": round(time.monotonic() - t0, 1)}
    return rows, meta
