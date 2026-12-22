"""The docs tier's scoped directive lint (the DOCS_SUITE successor).

`agentflow lint --all` judges every directive in the workspace, so one broken
file vetoes every docs-only branch. This module keeps the gate strict for the
branch's own directive files - every `error` finding there (any code,
branch-conflict included) still fails the candidate - and demotes errors in
directives the branch did not touch to an informational note.

`--all` reads the configured workspace (the LIVE checkout's main copies), not
the tree under verification, so each own directive that exists in the cwd tree
is linted from that branch copy (`agentflow lint <path> --json`; a non-active
copy is skipped, as `--all` skips it) and replaces the workspace copy's
findings; an own path absent from the cwd keeps the workspace result. A branch that fixes a directive is judged on the fix.

By DEFAULT only the own files are linted (one `lint <path> --json` each, seconds):
the workspace-wide `lint --all` pass costs 25-30 minutes of disk-bound work and
only feeds the informational "other directives" note, so it is OPT-IN - pass
`--others` or set LINT_SCOPE_OTHERS=1 (the docs tier sets neither). Without it an
own path with no copy in the cwd tree (a deleted file) is skipped, and the repo
name for repo-scoped checks comes from a few stat calls over the workspace's
top-level dirs (unique match) instead of the --all listing.

Pure functions plus main(argv) for
`python -m agentflow_loop.lint_scope [--others] <own1> <own2> ...`; the only I/O is
the `agentflow lint --all --json` call (run_lint, opt-in) and one `agentflow lint
<path> --json` per own file (lint_file), both injected so tests never shell out.
Exit 0 = no veto, 1 = veto.

Both lint calls go through this interpreter (`sys.executable -m
agentflow_loop.cli lint`), never `uv run agentflow`: this module's cwd is the
tree under verification - a non-AgentFlow worktree whose venv has no
agentflow_loop - so `uv run` resolved the WRONG environment and crashed
(PokeAgent__91a6a1e9fa2c, 2026-11-15). The lane's interpreter carries the
package wherever the tree lives.
"""

from __future__ import annotations

import fnmatch
import json
import os
import subprocess
import sys

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
_DIRECTIVE_GLOB = "docs/directives/*.md"
_LINT_CMD = [sys.executable, "-m", "agentflow_loop.cli", "lint", "--all", "--json"]
_NO_DIRECTIVES = "lint-scope: no directive files in this diff; nothing to lint"
_OTHERS_FLAG = "--others"
_OTHERS_ENV = "LINT_SCOPE_OTHERS"

#: Wall-clock ceiling for ONE `agentflow lint` call. Lint itself scans every
#: directive in the workspace, so a cold run can still take minutes; the old
#: 600s was eaten before lint ran meaningfully and the docs
#: tier returned `not_safe` on healthy diffs
#: (docs/notes/2026-11-10-verify-lane-timeout-and-starvation.md). 1800s matches
#: verify.DEFAULT_TIMEOUT_S's convention; the suite's own outer limit still
#: bounds the whole lint_scope run, and AGENTFLOW_LINT_SCOPE_TIMEOUT_S
#: overrides per install without touching the config schema (the verify
#: clone's seeded toml never carries a [lint_scope] section anyway).
LINT_TIMEOUT_S = int(os.environ.get("AGENTFLOW_LINT_SCOPE_TIMEOUT_S", "1800"))


def own_directives(files) -> list[str]:
    """The diff's own directive files: entries matching docs/directives/*.md
    (fnmatch, forward slashes), deduplicated, order kept."""
    seen, out = set(), []
    for f in files or []:
        path = str(f).strip().replace("\\", "/")
        if fnmatch.fnmatch(path, _DIRECTIVE_GLOB) and path not in seen:
            seen.add(path)
            out.append(path)
    return out


def _norm(path: str) -> str:
    return str(path).replace("\\", "/").lstrip("./")


def split(findings_by_path, own):
    """(veto, note): veto = `level == "error"` findings whose path (normalized,
    compared by repo-relative path or basename) is in `own` - every code vetoes
    there. note = error findings on every other path, always informational, so
    a branch-conflict on someone else's directive can never veto this branch."""
    own_set = {_norm(p) for p in own}
    own_base = {p.rsplit("/", 1)[-1] for p in own_set}
    veto, note = [], []
    for path, findings in (findings_by_path or {}).items():
        path = _norm(path)
        bucket = veto if path in own_set or path.rsplit("/", 1)[-1] in own_base \
            else note
        for f in findings or []:
            if isinstance(f, dict) and f.get("level") == "error":
                bucket.append((path, f))
    return veto, note


def verdict(veto, note):
    """(rc, text): rc 1 iff `veto` is non-empty. The vetoing findings first,
    then one informational line - `note: N error(s) in M other directive(s) (not a veto
    for this branch)` - plus the first 5 other paths."""
    lines = [f"veto: {p}:{f.get('line') or 0}: {f.get('code')}: {f.get('message')}"
             for p, f in veto]
    others = list(dict.fromkeys(p for p, _f in note))
    if note:
        lines.append(
            f"note: {len(note)} error(s) in {len(others)} other directive(s) "
            "(not a veto for this branch): " + ", ".join(others[:5])
            + (f", +{len(others) - 5} more" if len(others) > 5 else ""))
    if not lines:
        lines.append("lint-scope: clean")
    return (1 if veto else 0), "\n".join(lines)


def _parse(json_text: str) -> dict:
    """`lint --json` output -> {normalized path: [findings]}; ValueError when
    the payload is not the documented list of {"path", "findings"} objects."""
    data = json.loads(json_text)
    if not isinstance(data, list):
        raise ValueError("expected a list of {path, findings} objects")
    out = {}
    for entry in data:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            raise ValueError("a lint entry without a string 'path'")
        out.setdefault(_norm(entry["path"]), []).extend(
            f for f in (entry.get("findings") or []) if isinstance(f, dict))
    return out


def _run_lint(_paths):
    """The workspace call: `agentflow lint --all --json` -> (rc, stdout). The
    own-paths argument is informational only - the workspace-wide run is the
    ambient picture split() scopes down; the own files' verdicts come from
    _lint_file."""
    proc = subprocess.run(_LINT_CMD, capture_output=True, text=True,
                          timeout=LINT_TIMEOUT_S,
                          stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    return proc.returncode, proc.stdout


def _lint_file(path, repo=None):
    """The branch-tree call: `agentflow lint <path> --json` on the cwd copy ->
    (rc, stdout), or None when `path` is not a file under the cwd. `repo`
    (when known) keeps the repo-scoped checks pointed at the right repo, since
    a branch tree outside the workspace has no repo name of its own). A branch
    copy that is not active (Done, Superseded, no queue block) is skipped
    exactly as `--all` skips it: (0, "[]")."""
    if not os.path.isfile(path):
        return None
    from agentflow_loop.directive_lint import _is_active_status
    from directive_queue_mcp import queue_block
    with open(path, encoding="utf-8", errors="replace") as fh:
        if not _is_active_status(queue_block.parse(fh.read())):
            return 0, "[]"
    cmd = [sys.executable, "-m", "agentflow_loop.cli", "lint", path, "--json"]
    if repo:
        cmd += ["--repo", repo]
    proc = subprocess.run(cmd, capture_output=True, text=True,
                          timeout=LINT_TIMEOUT_S,
                          stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    return proc.returncode, proc.stdout


def _repo_of(ambient, path):
    """The repo name of `path`'s workspace copy (`<repo>/docs/directives/X.md`
    in the --all output), or None when that copy is not listed."""
    base = path.rsplit("/", 1)[-1]
    for key in ambient:
        head, sep, name = key.rpartition("/docs/directives/")
        if sep and name == base and "/" in head:
            return head.rsplit("/", 1)[-1]
    return None


def _workspace_repo(path):
    """The repo name of `path`'s workspace copy (`<workspace>/<repo>/<path>`), or
    None when no repo holds it or more than one does (ambiguous). A few stat calls
    over the workspace's top-level dirs - never a lint scan; any failure is None
    (lint then derives the repo from the path itself)."""
    try:
        from directive_queue_mcp import config as qconfig
        root = os.fspath(qconfig.WORKSPACE_ROOT)
        hits = [e for e in sorted(os.listdir(root))
                if os.path.isfile(os.path.join(root, e, path))]
    except Exception:                                           # noqa: BLE001
        return None
    return hits[0] if len(hits) == 1 else None


def _prefer_branch_copies(ambient, own, lint_file, fallback_repo=None):
    """`ambient` ({path: findings} from --all) with each own directive's
    workspace-copy entries replaced by the findings of its branch-tree copy,
    keyed by the own (repo-relative) path. An own path with no branch copy
    keeps its ambient entries. ValueError on a failed or unparseable file lint
    (the caller fails closed)."""
    merged = dict(ambient)
    for path in own:
        base = path.rsplit("/", 1)[-1]
        repo = _repo_of(ambient, path) or (fallback_repo(path) if fallback_repo else None)
        got = lint_file(path, repo)
        if got is None:
            continue
        rc, json_text = got
        if rc not in (0, 1):
            raise ValueError(f"lint of {path} exited {rc} (a crash, not findings)")
        findings = [f for fs in _parse(json_text).values() for f in fs]
        for key in [k for k in merged if k == path or k.rsplit("/", 1)[-1] == base]:
            del merged[key]
        merged[path] = findings
    return merged


def main(argv=None, *, run_lint=_run_lint, lint_file=_lint_file,
         workspace_repo=_workspace_repo, others=None) -> int:
    """argv = the branch's own directive paths (may be empty; `--others` opts in
    to the workspace-wide pass, as does others=True or LINT_SCOPE_OTHERS=1).
    Fail closed: unreadable lint output or a crashed lint run returns 1, never
    clean."""
    args = list(sys.argv[1:] if argv is None else argv)
    if others is None:
        others = _OTHERS_FLAG in args \
            or os.environ.get(_OTHERS_ENV, "").strip().lower() in ("1", "true", "yes")
    own = own_directives(a for a in args if a != _OTHERS_FLAG)
    if not own:
        print(_NO_DIRECTIVES)
        return 0
    ambient_json, fallback = "[]", workspace_repo
    if others:
        fallback = None
        try:
            rc, ambient_json = run_lint(own)
        except Exception as exc:                                # noqa: BLE001
            print(f"lint-scope: lint failed to run: {exc}")
            return 1
        if rc not in (0, 1):                    # exit 1 reports findings; else crash
            print(f"lint-scope: lint exited {rc} (a crash, not findings)")
            return 1
    try:
        findings = _prefer_branch_copies(_parse(ambient_json), own, lint_file, fallback)
    except (TypeError, ValueError) as exc:
        print(f"lint-scope: unparseable lint output: {exc}")
        return 1
    except Exception as exc:                                    # noqa: BLE001
        print(f"lint-scope: lint failed to run: {exc}")
        return 1
    rc, text = verdict(*split(findings, own))
    print(text)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
