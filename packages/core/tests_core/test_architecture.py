"""The layered-architecture ratchet: step 0 of 2026-09-24-layered-architecture.md.

Two shrink-only guards, stdlib only (no network, no install — import-linter is
deferred because the dispatch sandbox cannot `uv add` it):

- **Edges.** Every cross-package import found by walking the source with `ast`
  must be in `docs/architecture/allowed-edges.toml` (the target layering) or in
  `docs/architecture/violations-baseline.txt` (today's exceptions). An edge in
  neither is a new violation and fails. A baseline edge no longer detected means
  the list is stale and also fails — the baseline only shrinks, one entry per
  migration step.
- **Size.** A source file at or over 600 lines must be listed in the baseline;
  a baseline entry whose file shrank below the limit fails as stale.
"""

import ast
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
DOCS = ROOT / "docs" / "architecture"
SIZE_LIMIT = 600

# Importable top-level module -> its package directory. Hardcoded on purpose:
# agentflow_free has zero sibling imports today, so a map
# glob-derived from observed edges would silently miss a typo in its name.
MODULES = {
    "agentflow_agents": "packages/agents/agentflow_agents",
    "agentflow_board": "packages/board/agentflow_board",
    "agentflow_budget": "packages/budget/agentflow_budget",
    "agentflow_chat": "packages/chat/agentflow_chat",
    "agentflow_free": "packages/free/agentflow_free",
    "agentflow_loop": "packages/loop/agentflow_loop",
    "agentflow_models": "packages/models/agentflow_models",
    "agentflow_web": "packages/web/agentflow_web",
    "directive_queue_mcp": "packages/queue/directive_queue_mcp",
    "devin_cli_mcp": "packages/devin/devin_cli_mcp",
    "agentflow_core": "packages/core/agentflow_core",
}


def _imported_tops(path: Path) -> list[str]:
    """Top-level module names this file imports; relative imports skipped."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names.append(node.module)
    return [name.split(".", 1)[0] for name in names]


def _source_files() -> list[Path]:
    """Every source .py under the mapped module dirs (tests_* dirs excluded by
    construction — the map points at import packages, not test packages)."""
    files = []
    for rel in MODULES.values():
        files += [p for p in (ROOT / rel).rglob("*.py") if "__pycache__" not in p.parts]
    return files


def _edges() -> set[tuple[str, str]]:
    """Detected cross-package import edges as (importing module, imported module)."""
    found = set()
    for home, rel in MODULES.items():
        for path in (ROOT / rel).rglob("*.py"):
            if "__pycache__" in path.parts:
                continue
            for top in _imported_tops(path):
                if top in MODULES and top != home:
                    found.add((home, top))
    return found


def _baseline(kind: str) -> set[str]:
    """`kind: value` payload lines of violations-baseline.txt; '#' and blank skipped."""
    out = set()
    for line in (DOCS / "violations-baseline.txt").read_text(encoding="utf-8").splitlines():
        if line.startswith(f"{kind}: "):
            out.add(line.split(": ", 1)[1])
    return out


def _baseline_edges() -> set[tuple[str, str]]:
    return {tuple(line.split(" -> ", 1)) for line in _baseline("edge")}


def _allowed_edges() -> set[tuple[str, str]]:
    table = tomllib.loads((DOCS / "allowed-edges.toml").read_text(encoding="utf-8"))
    return {(home, dep) for home, deps in table.items() for dep in deps}


def _oversized() -> set[str]:
    """Repo-relative paths of source files at or over SIZE_LIMIT lines."""
    return {p.relative_to(ROOT).as_posix() for p in _source_files()
            if len(p.read_text(encoding="utf-8").splitlines()) >= SIZE_LIMIT}


def test_no_new_cross_package_edges():
    new = sorted(e for e in _edges()
                 if e not in _allowed_edges() and e not in _baseline_edges())
    assert new == [], ("cross-package imports allowed by neither the target layering "
                       "nor the frozen baseline: "
                       + ", ".join(f"{a} -> {b}" for a, b in new))


def test_no_stale_baseline_edges():
    stale = sorted(_baseline_edges() - _edges())
    assert stale == [], ("baseline edges no longer detected - shrink the baseline: "
                         + ", ".join(f"{a} -> {b}" for a, b in stale))


def test_no_new_oversized_files():
    new = sorted(_oversized() - _baseline("size"))
    assert new == [], (f"source files at/over {SIZE_LIMIT} lines not in the baseline: "
                       + ", ".join(new))


def test_no_stale_baseline_sizes():
    stale = sorted(_baseline("size") - _oversized())
    assert stale == [], ("baseline files now under the limit - shrink the baseline: "
                         + ", ".join(stale))
