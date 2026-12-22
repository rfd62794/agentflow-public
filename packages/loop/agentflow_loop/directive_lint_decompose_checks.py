"""The decomposer-nudge lint check (Directive_Decomposer, §4.15).

`decompose-candidate` is a warning on oversized, enumerable work that carries
neither `## Decompose` nor `## Sub-tasks`.

Split from directive_lint_checks.py (at the 600-line size ratchet) the way the
sibling checks modules were: imported at directive_lint's tail so `@check`
registers onto the shared CHECKS list.
"""

from __future__ import annotations

from pathlib import Path

from agentflow_loop.directive_lint import Finding, LintContext, check


@check
def _decompose_candidate(text: str, path: Path, ctx: LintContext) -> list[Finding]:
    """§4.15 — the decomposer nudge (Directive_Decomposer): oversized,
    enumerable work carrying neither `## Decompose` nor `## Sub-tasks` gets
    one warning naming both counts — more than CRITERIA_WARN completion
    criteria, or a resolved scope spanning more than PACKAGES_WARN top-level
    groups (the partition rule's own thresholds, never copies). Warning only:
    an error would gate approve() on a split hint, and a directive that
    already marks or declares its split stays silent."""
    from directive_queue_mcp import criteria as qcriteria
    from directive_queue_mcp import decompose, subtasks

    if decompose.parse_marker(text) is not None:
        return []
    if any(subtasks._HEADING_RE.match(line.strip())
           for line in (text or "").splitlines()):
        return []
    from agentflow_loop.directive_lint_scope_files import checkout_root, scope_files

    root = checkout_root(path, ctx)
    if root is None:
        return []
    files = scope_files(root)
    resolved, _reasons = decompose.resolve_scope(text, files)
    groups = len(decompose.group_paths(resolved))
    n_criteria = len(qcriteria.criteria_items(text))
    crit_w, pkg_w = decompose.CRITERIA_WARN, decompose.PACKAGES_WARN
    try:                        # `[lint]` thresholds: per-call read, bad → default
        import tomllib
        from directive_queue_mcp import config as qconfig
        with open(qconfig._config_path(None), "rb") as _h:
            _lc = tomllib.load(_h).get("lint", {})
        crit_w, pkg_w = (v if isinstance(v, int) and not isinstance(v, bool) and v > 0
                         else d for v, d in zip((_lc.get("decompose_criteria_warn"),
                         _lc.get("decompose_packages_warn")), (crit_w, pkg_w)))
    except Exception:                                                # noqa: BLE001
        pass
    if n_criteria <= crit_w and groups <= pkg_w:
        return []
    return [Finding(path, None, "decompose-candidate",
                    f"{n_criteria} criteria (warn > {crit_w}) and scope "
                    f"spans {groups} top-level group(s) (warn > {pkg_w}) "
                    "— add ## Decompose (or write ## Sub-tasks) to split it "
                    "deterministically", "warning")]
