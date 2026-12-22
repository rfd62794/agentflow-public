"""Per-repo ref snapshot and row keys for the queue bookkeeping sweep.

The sweep's rows used to be measured one at a time, each paying its own
network fetches (merge_evidence refreshes the target and fetches the row's
branch per remote) and its own handful of local ref reads. This module is the
"do it once per repo per pass" half of the fix (Bookkeeping_Sweep_Coverage):

- ``snapshot(root)``: ONE ``git for-each-ref`` over the remote-tracking and
  local branch refs (about 0.15 s even on a 3,500-ref checkout) taken right
  after the pass's single fetch of the repo. Local only; it writes nothing.
- ``tips_digest(snap, names)``: a digest of just the refs a row's verdict can
  read (its branch, its base branch and the repo's default-branch names, on
  every remote and locally). Two passes that see the same digest and the same
  row file see the same git facts, so the first answer replays at zero cost
  instead of being re-derived after a 300 s TTL that is shorter than the gap
  between passes (the reason the row cache never hit).
- ``prefetch(...)``: the per-repo fetch + snapshot for every repo that has a
  candidate row, a few repos at a time, before any row is measured - the
  network round the sweep cannot avoid, paid once per repo and in parallel,
  never once per row.

Nothing here decides anything; the verdict code is untouched.
"""

from __future__ import annotations

import concurrent.futures
import contextvars
import hashlib

#: The refs a row's verdict reads: remote-tracking copies and local branches.
SNAPSHOT_REFS = ("refs/remotes", "refs/heads")
#: Branch names every repo's `into` target can be, whatever the row says.
DEFAULT_NAMES = ("main", "master", "dev")
#: Repos fetched at once. Network-bound and small; the Tower is shared.
PREFETCH_WORKERS = 4


def snapshot(repo_root, git=None, timeout: float = 60.0) -> dict[str, str] | None:
    """{ref: sha} for every remote-tracking and local branch ref of the repo,
    from a single local ``git for-each-ref`` (no network, no write). None when
    the read fails - the caller then keys nothing on tips and falls back to the
    short TTL, never to a guess."""
    if git is None:
        from directive_queue_mcp import store
        git = store.git
    try:
        got = git(repo_root, "for-each-ref", "--format=%(refname)\t%(objectname)",
                  *SNAPSHOT_REFS, timeout=timeout)
    except Exception:                                               # noqa: BLE001
        return None
    if got.returncode != 0:
        return None
    refs = {}
    for line in (got.stdout or "").splitlines():
        ref, _, sha = line.partition("\t")
        if ref and sha:
            refs[ref.strip()] = sha.strip()
    return refs


def _short(ref: str) -> str | None:
    """'directive/x' for refs/heads/directive/x and refs/remotes/<r>/directive/x."""
    if ref.startswith("refs/heads/"):
        return ref[len("refs/heads/"):]
    if ref.startswith("refs/remotes/"):
        return ref[len("refs/remotes/"):].partition("/")[2] or None
    return None


def tips_digest(snap: dict[str, str], names) -> str:
    """A short digest of the snapshot's refs named in `names` (any remote, or
    local). Empty names or an empty match still digest - to a stable constant
    - so "branch is gone everywhere" is a key like any other."""
    wanted = {n for n in names if n}
    rows = sorted(f"{ref} {sha}" for ref, sha in snap.items()
                  if _short(ref) in wanted)
    return hashlib.sha1("\n".join(rows).encode("utf-8", "replace")).hexdigest()[:16]


def text_digest(text) -> str:
    return hashlib.sha1(str(text).encode("utf-8", "replace")).hexdigest()[:12]


def evidence_of(seams, d, repo: str, file: str) -> tuple[str, str, str]:
    """(kind, sha, reason): the row-aware seam (no re-scan, no per-row fetch)
    when offered, else the legacy (repo, file) one."""
    row = getattr(seams, "evidence_row", None)
    return row(d, repo, file) if row else seams.evidence(repo, file)


def make_suffix(pass_, seams):
    """The row fingerprint's snapshot half: ``|<tips digest>|<file digest>``,
    or "" for a repo with no snapshot (its rows keep the legacy short TTL).
    The digest covers the row's branch and base branch plus the repo's default
    target names on every remote and locally; the file digest covers the
    directive text (scope paths, Head/Base commit) the verdict also reads. The
    per-repo name set and the file digest are memoized for the pass."""
    names_memo: dict = {}
    text_memo: dict = {}

    def suffix(d) -> str:
        repo = getattr(d, "repo", None)
        snap = pass_.snaps.get(repo)
        if snap is None:
            return ""
        branch = getattr(d, "queue_branch", None) or getattr(d, "branch", None)
        base = getattr(d, "base_branch", None)
        if repo not in names_memo:
            root = seams.repo_root(repo)
            try:
                with pass_.clamp():     # shares the pass's git memo
                    names_memo[repo] = {seams.done_target(root, None),
                                        *DEFAULT_NAMES}
            except Exception:                                       # noqa: BLE001
                names_memo[repo] = set(DEFAULT_NAMES)
        path = getattr(d, "path", None)
        if path not in text_memo:
            try:
                text_memo[path] = text_digest(seams.read_text(path))
            except Exception:                                       # noqa: BLE001
                text_memo[path] = "nofile"
        return (f"|{tips_digest(snap, {branch, base, *names_memo[repo]})}"
                f"|{text_memo[path]}")

    return suffix


def repo_order(pass_, steps) -> list[str]:
    """The repos to prefetch, step by step: each step's repos sorted by name
    and rotated to the repo its cursor sits in, so a pass whose budget ends
    mid-prefetch leaves the repos the cursor has not reached for the next one.
    `steps` = iterable of (step, [repo, ...])."""
    order: list[str] = []
    for step, repos in steps:
        names = sorted(set(repos))
        cursor = (pass_.resume.get(step) or "").partition("/")[0]
        at = next((i for i, r in enumerate(names) if r >= cursor), 0) if cursor else 0
        order += [r for r in names[at:] + names[:at] if r not in order]
    return order


def prefetch(pass_, seams, repos, fetch_cache, log, out, fetched) -> None:
    """Fetch (once) and snapshot every repo in `repos`, a few at a time, in
    the order given. A repo is skipped - left for its rows to defer - once the
    pass's budget is spent; one whose fetch fails or is backing off gets no
    snapshot and its rows skip exactly as before. `fetched` is
    bookkeeping_pass.fetched (kept a parameter so this module imports nothing
    from the pass). Each worker runs in a copy of the caller's context, so the
    pass's git deadline (store.call_deadline) bounds every fetch."""
    todo = [r for r in repos if r not in fetch_cache]
    if not todo:
        return

    def one(repo: str) -> None:
        if pass_.over_budget(repo):
            return                      # its rows defer; the cursor reaches it next pass
        with pass_.clamp():
            ok = fetched(seams, repo, fetch_cache, log, out, pass_)
            if ok and repo not in pass_.snaps:
                snap = seams.tips(seams.repo_root(repo))
                if snap is not None:    # unreadable: the repo keeps the short TTL
                    pass_.snaps[repo] = snap

    if len(todo) == 1 or PREFETCH_WORKERS <= 1:
        for repo in todo:
            one(repo)
        return
    with concurrent.futures.ThreadPoolExecutor(
            max_workers=min(PREFETCH_WORKERS, len(todo))) as pool:
        futures = [pool.submit(contextvars.copy_context().run, one, r)
                   for r in todo]
        for fut in futures:
            try:
                fut.result()
            except Exception:                                       # noqa: BLE001
                pass                    # a failed repo simply has no snapshot
