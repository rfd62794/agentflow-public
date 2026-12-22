"""The lint result cache: `lint_cache.json` under state_dir.

Split out of directive_lint.py (2026-10-11) to keep that module under the
architecture size ratchet (docs/architecture/violations-baseline.txt's
600-line guard) - a pure move, no behaviour change. `directive_lint` imports
this module *after* defining `Finding`/`LintResult`, the same late-import
shape directive_lint_checks uses, so this module can import them back
without a circular-import error; every name stays importable from
`directive_lint` via its re-export.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from agentflow_loop.directive_lint import Finding, LintResult


def _load_lint_cache(state_dir: Path) -> dict[str, LintResult]:
    """Load cached lint results from the state dir."""
    cache_file = state_dir / "lint_cache.json"
    if not cache_file.is_file():
        return {}
    try:
        data = json.loads(cache_file.read_text(encoding="utf-8"))
        # Reconstruct LintResult objects from JSON
        results = {}
        for key, result_data in data.items():
            path = Path(result_data["path"])
            findings = [
                Finding(path, f["line"], f["code"], f["message"],
                       f.get("level", "error"))
                for f in result_data.get("findings", [])
            ]
            results[key] = LintResult(path, findings)
        return results
    except Exception:                                    # noqa: BLE001
        return {}


def _save_lint_cache(state_dir: Path, cache: dict[str, LintResult]) -> None:
    """Save lint results cache to the state dir; entries keyed under an old
    rules version are dropped here so they never accumulate."""
    from agentflow_loop.lint_cache_key import rules_version

    state_dir.mkdir(parents=True, exist_ok=True)
    cache_file = state_dir / "lint_cache.json"
    current = "|v" + rules_version()
    try:
        data = {
            key: {"path": str(result.path),
                  "findings": [{"line": f.line, "code": f.code,
                                "message": f.message, "level": f.level}
                               for f in result.findings]}
            for key, result in cache.items() if key.endswith(current)
        }
        # tmp + replace: a concurrent reader (another pass, the CLI) never sees a
        # half-written file, which load would discard as corrupt - a cold pass.
        tmp = cache_file.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(tmp, cache_file)
    except Exception:                                    # noqa: BLE001
        pass  # cache failures are silent
