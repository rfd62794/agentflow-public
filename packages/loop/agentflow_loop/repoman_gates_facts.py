"""The fact gatherer for `agentflow repoman-check` - the only module of the
three that runs git.

Every call is local and read-only (`--no-optional-locks status --porcelain`,
`rev-parse`, `ls-tree`, `branch -r`, `show`, `cat-file --batch`,
`worktree list --porcelain`): no fetch,
no gh, no network. `--no-optional-locks` keeps `status` from refreshing the
index and taking index.lock - the verb never writes, not even incidentally.
origin/main is read as the local ref it is, and RepoState carries its sha so
the verb's summary can say "origin/main as of <sha>" - a stale ref is
visible, never silently trusted.

Open-PR evidence (draft_claims' third source after origin/main and remote
branches) is whatever local refs the checkout already tracks: a remote branch
named like a pull ref (`<remote>/pr/<n>`, `<remote>/pull/<n>`,
`<remote>/pull-requests/<n>`) lands in open_pr_files; every other remote
branch lands in remote_files. A checkout that fetches no pull refs simply has
an empty map - the duplicate check still covers main and branches.

`run` is injectable so tests hand in canned command output; the real tmp_path
repo tests use subprocess.run itself.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

from agentflow_loop.repoman_gates import RepoState, _title_line

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

# `ls-tree -z`: NUL-terminated, verbatim paths. Without it core.quotePath
# C-quotes a non-ASCII name ("Caf\303\251_...") and the quoted key matches
# no real path - a non-ASCII batch file could not be told apart from a
# stranger and flagged itself as duplicate-live-directive.
_LS_ENTRY_RE = re.compile(r"^\d+\s+blob\s+([0-9a-f]+)\t(.+)$")
#: A remote-tracking ref that names a pull request rather than a branch:
#: `origin/pr/12`, `upstream/pull/45`, `origin/pull-requests/7`.
_PR_REF_RE = re.compile(r"/(?:pr|pull|pull-requests)/\d+$")


def _git(repo: Path, run, *args) -> tuple[int, str]:
    """(code, stdout+stderr) for `git -C <repo> <args>`; -1 when it could not
    even run - the caller degrades to empty facts, never raises.

    git writes UTF-8 bytes; `text=True` alone would decode with the locale's
    ANSI codepage (cp1252 on Windows), which raises UnicodeDecodeError on some
    non-ASCII titles and mojibakes the rest - a silently empty title makes
    duplicate-live-directive miss the file. Decode as UTF-8, always."""
    try:
        r = run(["git", "-C", str(repo), *args], capture_output=True,
                text=True, encoding="utf-8", errors="replace",
                timeout=120, stdin=subprocess.DEVNULL,
                creationflags=_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return -1, ""
    return r.returncode, (r.stdout or "") + (r.stderr or "")


def show_text(repo: Path, run, ref: str, path: str) -> str | None:
    """`<ref>:<path>`'s content, or None - the CLI's way to read a batch file
    that exists only on a remote branch (uncommitted-live's branch-only case)."""
    code, out = _git(repo, run, "show", f"{ref}:{path}")
    return out if code == 0 else None


def _file_text(repo: Path, git, rel: str) -> str | None:
    """A repo file's text: the working tree first, origin/main after - so a
    file the batch itself adds still counts."""
    try:
        f = Path(repo) / rel
        if f.is_file():
            return f.read_text(encoding="utf-8", errors="replace")
    except OSError:
        pass
    code, out = git("show", f"origin/main:{rel}")
    return out if code == 0 else None


def _blob_titles(repo: Path, run, shas: list[str]) -> dict[str, str]:
    """{sha: title line} for every blob in one `cat-file --batch` round trip -
    one `git show` per blob cost ~24s across a 539-directive tree. Binary
    mode: --batch reports byte sizes, so the payload is sliced as bytes and
    decoded UTF-8 per blob."""
    if not shas:
        return {}
    try:
        r = run(["git", "-C", str(repo), "cat-file", "--batch"],
                input="\n".join(shas).encode("utf-8"), capture_output=True,
                timeout=120, creationflags=_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    out = r.stdout or b""
    if r.returncode != 0:
        return {}
    titles: dict[str, str] = {}
    pos = 0
    for sha in shas:
        nl = out.find(b"\n", pos)
        if nl < 0:
            break
        header = out[pos:nl].split(b" ")         # "<sha> <type> <size>"
        pos = nl + 1
        if len(header) < 3:                      # "<sha> missing" - no payload
            titles.setdefault(sha, "")
            continue
        try:
            size = int(header[2])
        except ValueError:
            break
        # the one title rule, shared with the batch path - a preamble line
        # before the heading must not split the two into different titles
        titles[sha] = _title_line(
            out[pos:pos + size].decode("utf-8", "replace"))
        pos += size + 1                          # payload + trailing newline
    return titles


def _isolated(repo: Path, git) -> bool:
    """A `.worktrees*` checkout or a split git-dir/common-dir - the dispatch
    worktree, where a dirty tree is the run's own business (live-checkout-dirty
    fires only on the shared live checkout)."""
    if any(part.lower().startswith(".worktrees") for part in Path(repo).parts):
        return True
    _c1, gd = git("rev-parse", "--git-dir")
    _c2, cd = git("rev-parse", "--git-common-dir")
    gd, cd = gd.strip(), cd.strip()
    if not gd or not cd:
        return False
    try:
        same = (Path(repo, gd).resolve() == Path(repo, cd).resolve())
    except OSError:
        return False
    return not same


def _main_worktree_branch(output: str) -> str | None:
    """The branch in the first `worktree list --porcelain` record.

    git guarantees the main worktree - the live checkout whose branch the
    queue bookkeeping rides on - is listed first, even when the command runs
    from a linked worktree. `detached`/`bare` or a missing branch line means
    there is no branch fact to gather.
    """
    for line in output.splitlines():
        if not line.strip():
            break                         # end of the first record
        if line in {"bare", "detached"}:
            return None
        key, _sep, value = line.partition(" ")
        if key == "branch" and value.startswith("refs/heads/"):
            branch = value.removeprefix("refs/heads/").strip()
            return branch or None
    return None


def _live_queue_ref(git) -> str | None:
    """`origin/<branch>` for the live checkout, None when unresolvable."""
    code, out = git("worktree", "list", "--porcelain")
    if code != 0:
        return None
    branch = _main_worktree_branch(out)
    return f"origin/{branch}" if branch else None


def gather(repo: Path, *, run=subprocess.run) -> RepoState:
    """Collect every fact repoman_gates.check_batch reads. Never raises: each
    failed probe degrades to the empty fact, which the checks read as
    "absent", not as "fine"."""
    repo = Path(repo)

    def git(*args) -> tuple[int, str]:
        return _git(repo, run, *args)

    _c, out = git("rev-parse", "--abbrev-ref", "HEAD")
    branch = out.strip().splitlines()[0] if out.strip() else ""
    queue_ref = _live_queue_ref(git)
    _c, out = git("--no-optional-locks", "status", "--porcelain")
    porcelain = tuple(l for l in out.splitlines() if l.strip())

    code, out = git("rev-parse", "--verify", "--quiet", "origin/main")
    main_sha = out.strip().splitlines()[0] if code == 0 and out.strip() else None
    main_files: frozenset[str] = frozenset()
    if main_sha:
        code, out = git("ls-tree", "-r", "-z", "--name-only", "origin/main")
        if code == 0:
            main_files = frozenset(l for l in out.split("\0") if l.strip())

    code, out = git("branch", "-r")
    refs = [l.strip() for l in out.splitlines()
            if code == 0 and l.strip() and "->" not in l]
    blob_titles: dict[str, str] = {}
    live_titles: dict[str, str] = {}

    def entries(ref: str) -> dict[str, str]:
        """{blob sha: path} for docs/directives on `ref`."""
        code, out = git("ls-tree", "-r", "-z", ref, "--", "docs/directives/")
        return dict(m.groups() for m in
                    (_LS_ENTRY_RE.match(l) for l in out.split("\0"))
                    if m) if code == 0 else {}

    remote_files: dict[str, frozenset[str]] = {}
    open_pr_files: dict[str, frozenset[str]] = {}
    ref_entries: list[tuple[str, dict[str, str]]] = []
    if main_sha:
        ref_entries.append(("origin/main", entries("origin/main")))
    for ref in refs:
        ent = entries(ref)
        ref_entries.append((ref, ent))
        if _PR_REF_RE.search(ref):
            open_pr_files[ref] = frozenset(ent.values())
        else:
            remote_files[ref] = frozenset(ent.values())

    # one batched read for every unseen blob: the same content across
    # branches is fetched once, keyed by blob sha
    unseen = list(dict.fromkeys(
        sha for _ref, ent in ref_entries for sha in ent))
    blob_titles.update(_blob_titles(repo, run, unseen))
    for ref, ent in ref_entries:
        for sha, path in ent.items():
            live_titles[f"{ref}:{path}"] = blob_titles.get(sha, "")

    return RepoState(
        repo=repo.name, repo_root=str(repo), branch=branch,
        porcelain=porcelain, main_files=main_files,
        remote_files=remote_files, open_pr_files=open_pr_files,
        live_titles=live_titles, is_isolated_worktree=_isolated(repo, git),
        pyproject_text=_file_text(repo, git, "pyproject.toml"),
        baseline_red_text=_file_text(repo, git, "docs/baseline-red.txt"),
        origin_main_sha=main_sha, queue_ref=queue_ref)
