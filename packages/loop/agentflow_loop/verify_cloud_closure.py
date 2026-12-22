"""Bounded static AST transitive import-closure check for cloud verify
acceptance (Verify_Cloud_Lane P2.2).
"""

from __future__ import annotations

import ast
import os
import subprocess
import time
from pathlib import Path

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
MAX_CLOSURE_FILES = 2000
MAX_CLOSURE_SECONDS = 15.0


def _module_map(py_paths: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for p in py_paths:
        parts = p.split("/")
        rel = parts[2:] if len(parts) >= 3 and parts[0] == "packages" else parts
        if not rel:
            continue
        mod = ".".join(rel[:-1]) if rel[-1] == "__init__.py" \
            else ".".join((*rel[:-1], rel[-1][:-3]))
        if mod:
            out[mod] = p
    return out


def _imports_of(src: str, path: str) -> list[str]:
    tree = ast.parse(src)
    parts = path.split("/")
    pkg_parts = parts[2:-1] if len(parts) >= 3 and parts[0] == "packages" else parts[:-1]
    out: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out.extend(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                out.append(node.module)
                out.extend(f"{node.module}.{a.name}" for a in node.names)
            elif node.level > 0 and node.level - 1 <= len(pkg_parts):
                base = pkg_parts[:len(pkg_parts) - (node.level - 1)]
                mod = ".".join((*base, node.module)) if node.module else ".".join(base)
                if mod:
                    out.append(mod)
                    out.extend(f"{mod}.{a.name}" for a in node.names)
    return out


def _batch_read(repo_root: Path, base_sha: str, paths: list[str]) -> dict[str, str] | None:
    """Fast batch blob read via `git cat-file --batch` for real repos."""
    try:
        req = "".join(f"{base_sha}:{p}\n" for p in paths)
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "cat-file", "--batch"],
            input=req.encode("utf-8"), capture_output=True, timeout=15,
            creationflags=_NO_WINDOW)
        if proc.returncode != 0:
            return None
        raw = proc.stdout
        pos, result = 0, {}
        for p in paths:
            nl = raw.find(b"\n", pos)
            if nl < 0:
                return None
            hdr = raw[pos:nl].decode("utf-8", errors="replace").split()
            pos = nl + 1
            if len(hdr) < 3 or hdr[1] != "blob":
                return None
            size = int(hdr[2])
            result[p] = raw[pos:pos + size].decode("utf-8", errors="replace")
            pos += size + 1
        return result
    except Exception:                                                    # noqa: BLE001
        return None


def closure_hit(changed: set[str], seeds: set[str], repo_root, base_sha: str,
                git, *, max_files: int = MAX_CLOSURE_FILES,
                max_seconds: float = MAX_CLOSURE_SECONDS) -> str | None:
    """Fail-closed bounded AST closure check from `seeds` at `base_sha`."""
    if not seeds:
        return "no skipped test files"
    if not any(f.endswith(".py") for f in changed):
        return None
    if repo_root is None or git is None or not base_sha:
        return "import-closure scan unavailable"
    code, out = git(repo_root, "ls-tree", "-r", "--name-only", base_sha)
    if code != 0:
        return "import-closure scan failed (ls-tree)"
    py_paths = [ln.strip() for ln in out.splitlines() if ln.strip().endswith(".py")]
    mod_map = _module_map(py_paths)
    from agentflow_loop import verify
    blobs = _batch_read(Path(repo_root), base_sha, py_paths) \
        if git is verify._git and (Path(repo_root) / ".git").exists() else None
    t0 = time.monotonic()
    seen = set(seeds)
    queue = sorted(seeds)
    while queue:
        if len(seen) > max_files or (time.monotonic() - t0) > max_seconds:
            return "import-closure scan exceeded bound"
        cur = queue.pop(0)
        if blobs is not None:
            src = blobs.get(cur)
            if src is None:
                return f"import-closure scan unreadable: {cur}"
        else:
            c2, src = git(repo_root, "show", f"{base_sha}:{cur}")
            if c2 != 0:
                return f"import-closure scan unreadable: {cur}"
        try:
            imports = _imports_of(src, cur)
        except SyntaxError:
            return f"import-closure scan syntax error: {cur}"
        for mod in imports:
            target = mod_map.get(mod)
            if target:
                if target in changed:
                    return f"changed path in import closure of skipped test: {target}"
                if target not in seen:
                    seen.add(target)
                    queue.append(target)
    return None
