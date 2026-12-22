"""One bounded, shared read of the mailbox relay branch for a doctor pass.

doctor's `mailbox_checks` reads the relay branch twice - `collect_view` for the
manager verdict and `relay_status` for the replication-lag rows - and each read
was its own `git fetch` plus one `git show` per relay file (~60 files, ~125
git processes per pass, 10-60s once the machine is loaded). That pass sits
inside the pulse flow level's 300s hard stop (`doctor: peers` step).

`SnapshotBranch` is a `mailbox_relay.Branch` whose answers are computed once:

- `fetch()` runs once (a failure is remembered and re-raised, never retried
  inside the pass), under FETCH_TIMEOUT_S instead of the 120s default;
- `files()` is one `git ls-tree` of the relay dir, memoized;
- every blob under the dir is read in ONE `git cat-file --batch` call.

Same tip, same files, same text as the per-file `git show` path - only the
process count changes. Anything the snapshot cannot answer (a different
prefix, a failed batch read) falls back to the plain Branch call. Only a real,
unmodified `Branch` is wrapped (`wrap`); an injected fake is returned as is.
"""
from __future__ import annotations

import subprocess
import time

from . import mailbox_relay
from .mailbox_relay import Branch, RelayError
from .repo_env import clean_env

FETCH_TIMEOUT_S = 30.0       # one git call in a doctor pass (Branch's own default: 120)
BATCH_TIMEOUT_S = 60.0       # the single cat-file --batch read
FALLBACK_BUDGET_S = 30.0     # all per-file `git show` fallbacks together, after a failed batch
PREFIX = "relay/"
_UNSET = object()
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0


def _bounded_git(timeout_s: float):
    """mailbox_relay._git with a caller-chosen timeout. Only `fetch` turns a timeout
    into a failed command (code 124, which Branch.fetch raises as RelayError); any
    other call must raise, because Branch reads a non-zero code as "no answer" -
    an empty file list or a missing tip would pass for an empty, healthy relay."""
    def git(repo, *args, input_text=None, env=None):
        env = {**clean_env(repo), "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "Never",
               **(env or {})}
        try:
            r = subprocess.run(
                ["git", *args], cwd=str(repo), input=input_text, capture_output=True,
                text=True, encoding="utf-8", errors="replace", env=env,
                stdin=None if input_text is not None else subprocess.DEVNULL,
                creationflags=_NO_WINDOW, timeout=timeout_s)
        except subprocess.TimeoutExpired:
            if args and args[0] == "fetch":
                return 124, f"timed out after {timeout_s:.0f}s"
            raise RelayError(f"git {args[0] if args else ''} timed out after "
                             f"{timeout_s:.0f}s") from None
        return r.returncode, (r.stdout if r.returncode == 0 else r.stderr)
    return git


def _cat_batch(repo, shas: list[str], timeout_s: float) -> dict[str, bytes] | None:
    """{sha: content} for every blob via one `git cat-file --batch`; None on any
    failure (the caller falls back to per-file reads)."""
    if not shas:
        return {}
    try:
        r = subprocess.run(
            ["git", "cat-file", "--batch"], cwd=str(repo), input="".join(
                f"{s}\n" for s in shas).encode("ascii"),
            capture_output=True, env={**clean_env(repo), "GIT_TERMINAL_PROMPT": "0"},
            creationflags=_NO_WINDOW, timeout=timeout_s)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    out, data, pos = {}, r.stdout, 0
    while pos < len(data):
        end = data.find(b"\n", pos)
        if end < 0:
            return None
        header = data[pos:end].split()
        if len(header) != 3 or header[1] != b"blob":
            return None                                  # "<sha> missing" or a tree
        size = int(header[2])
        out[header[0].decode("ascii")] = data[end + 1:end + 1 + size]
        pos = end + 1 + size + 1                         # the blob, then its newline
    return out


class SnapshotBranch(Branch):
    """A read-only snapshot: the write methods raise."""

    def __init__(self, base: Branch, *, fetch_timeout_s: float = FETCH_TIMEOUT_S,
                 fallback_budget_s: float = FALLBACK_BUDGET_S, clock=time.monotonic):
        self._clock, self._fallback_left = clock, fallback_budget_s
        super().__init__(base.repo, base.branch, remote=base.remote,
                         git=_bounded_git(fetch_timeout_s))
        self._tip = _UNSET
        self._error: RelayError | None = None
        self._listing = _UNSET                       # [(type, sha, path)] at self._tip
        self._blobs: dict[str, bytes] | None | object = _UNSET

    def append_many(self, *args, **kwargs):
        raise RelayError("relay snapshot is read-only")

    def _commit(self, *args, **kwargs):
        raise RelayError("relay snapshot is read-only")

    def _slow_read(self, path: str, tip: str | None) -> str:
        """Branch.read (one `git show`) under a TOTAL budget shared by every fallback
        read in the pass, so a failed batch cannot turn into 60 slow calls."""
        if self._fallback_left <= 0:
            raise RelayError("relay snapshot: per-file read budget spent")
        started = self._clock()
        try:
            return super().read(path, tip)
        finally:
            self._fallback_left -= self._clock() - started

    def fetch(self) -> str | None:
        if self._tip is _UNSET:
            try:
                self._tip = super().fetch()
            except RelayError as exc:
                self._tip, self._error = None, exc
        if self._error is not None:
            raise self._error
        return self._tip

    def _list(self, tip: str):
        """The relay dir's entries at `tip` (one ls-tree), memoized for the tip the
        snapshot fetched; None when it cannot be listed or `tip` is another commit."""
        if tip != self._tip:
            return None
        if self._listing is _UNSET:
            code, out = self.git(self.repo, "ls-tree", tip, PREFIX)
            rows = None
            if code == 0:
                rows = []
                for line in out.splitlines():
                    meta, _, path = line.partition("\t")
                    parts = meta.split()
                    if len(parts) == 3 and path:
                        rows.append((parts[1], parts[2], path))
            self._listing = rows
        return self._listing

    def files(self, prefix: str = PREFIX, tip: str | None = None) -> list[str]:
        tip = self.fetch() if tip is None else tip
        if tip is None:
            return []
        rows = self._list(tip) if prefix == PREFIX else None
        if rows is None:
            return super().files(prefix, tip)
        return [path for _t, _s, path in rows]

    def read(self, path: str, tip: str | None) -> str:
        rows = self._list(tip) if tip is not None else None
        if rows is None:
            return self._slow_read(path, tip)
        if self._blobs is _UNSET:
            self._blobs = _cat_batch(
                self.repo, sorted({s for t, s, _p in rows if t == "blob"}), BATCH_TIMEOUT_S)
        if self._blobs is None:
            return self._slow_read(path, tip)
        # (Branch.files() whitespace-splits its listing, so a name with a space was never
        # read by the old path either; here ls-tree's tab-separated rows keep it whole.)
        # `git ls-tree` quotes a non-ASCII name ("\303\251..."), exactly as files()
        # returns it; the old per-file `git show tip:<quoted>` read "" for those,
        # these rows read the real blob. Deliberate: more mail visible, not less.
        for kind, sha, p in rows:
            if p == path:
                body = self._blobs.get(sha) if kind == "blob" else None
                return body.decode("utf-8", errors="replace") if body is not None else ""
        return self._slow_read(path, tip)                 # not under relay/: ask git


def wrap(branch):
    """A SnapshotBranch over a real Branch; None and injected fakes pass through."""
    if type(branch) is Branch and branch.git is mailbox_relay._git:
        return SnapshotBranch(branch)
    return branch
