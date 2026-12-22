"""Changed-path classification and Windows-API token scan for cloud verify
acceptance (Verify_Cloud_Lane P2) and auto-stamp (Deliverable B).
"""

from __future__ import annotations

import fnmatch
import hashlib
import re

from agentflow_loop.verify_cloud_closure import (  # noqa: F401 - re-exported
    MAX_CLOSURE_FILES, MAX_CLOSURE_SECONDS, closure_hit,
)

SKIP_LIST_PATH = "docs/verify/linux_platform_skips.txt"
DEFAULT_DENY_GLOBS = ("docs/verify/*", "conftest.py", "*/conftest.py")

_WIN_TOKENS = (
    "msvcrt", "winreg", "windll", "sys.platform",
    "CREATE_NO_WINDOW", "schtasks", ".ps1", ".bat",
)
_OS_NT_RE = re.compile(r"""os\.name\s*==\s*['"]nt['"]""")


def parse_skip_list(text: str | None) -> list[str]:
    """Non-empty, non-comment node IDs from `linux_platform_skips.txt`."""
    if not isinstance(text, str) or not text.strip():
        return []
    return [ln.strip() for ln in text.splitlines()
            if ln.strip() and not ln.strip().startswith("#")]


def list_sha(text: str | None) -> str:
    """Normalized sha256 of the approved skip list text, or '' if absent/empty."""
    if not isinstance(text, str) or not text.strip():
        return ""
    return hashlib.sha256(text.replace("\r\n", "\n").encode("utf-8")).hexdigest()


def ids_sha(nodeids) -> str:
    """sha256 of the sorted skipped node IDs, or '' if empty."""
    items = sorted(str(x).strip() for x in (nodeids or ()) if str(x).strip())
    if not items:
        return ""
    return hashlib.sha256("\n".join(items).encode("utf-8")).hexdigest()


def skipped_files(nodeids) -> set[str]:
    """Repo-relative test file paths named in the approved skip list."""
    out = set()
    for nid in nodeids or ():
        s = str(nid).strip()
        if s:
            out.add(s.split("::", 1)[0].replace("\\", "/"))
    return out


def touches_gate(path: str) -> bool:
    """True when `path` belongs to the verify/skip/gate machinery itself."""
    p = path.replace("\\", "/").lstrip("./")
    name = p.rsplit("/", 1)[-1]
    return (p == SKIP_LIST_PATH
            or name in ("conftest.py", "platform_skips.py", "merge_defer.py")
            or fnmatch.fnmatch(name, "verify*.py"))


def added_win_token(diff: str | None) -> str | None:
    """First Windows-API token found in added lines of `diff`, else None."""
    if diff is None:
        return None
    for line in diff.splitlines():
        if not line.startswith("+") or line.startswith("+++"):
            continue
        for tok in _WIN_TOKENS:
            if tok in line:
                return tok
        if _OS_NT_RE.search(line):
            return 'os.name == "nt"'
    return None


def check_paths(files, diff, *, pure_globs, deny_globs, skipped_test_files=(),
                repo_root=None, base_sha: str | None = None, git=None,
                check_closure: bool = True, max_files: int = MAX_CLOSURE_FILES,
                max_seconds: float = MAX_CLOSURE_SECONDS) -> tuple[bool, str]:
    """Validate changed paths and diff against pure/deny globs, gate files,
    Windows-API tokens, skipped test files, and AST import closure."""
    if not isinstance(files, (list, tuple)) or not files:
        return False, "files list empty or unknown"
    norm = [str(f).strip().replace("\\", "/") for f in files if str(f).strip()]
    if not norm or len(norm) != len(files):
        return False, "files list empty or malformed"
    if not pure_globs:
        return False, "pure_globs is empty"
    skipped_set = {str(s).strip().replace("\\", "/") for s in skipped_test_files if s}
    for f in norm:
        if touches_gate(f):
            return False, f"PR touches gate/verify path: {f}"
        if f in skipped_set:
            return False, f"PR touches skipped test file: {f}"
        if any(fnmatch.fnmatch(f, g) for g in deny_globs):
            return False, f"path matches deny_globs: {f}"
        if not any(fnmatch.fnmatch(f, g) for g in pure_globs):
            return False, f"path outside pure_globs: {f}"
    if diff is None:
        return False, "diff missing"
    tok = added_win_token(diff)
    if tok:
        return False, f"added line contains Windows-API token ({tok})"
    if check_closure:
        hit = closure_hit(set(norm), skipped_set, repo_root, base_sha or "",
                          git, max_files=max_files, max_seconds=max_seconds)
        if hit:
            return False, hit
    return True, ""
