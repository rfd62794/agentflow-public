"""The deterministic decomposer's I/O side — `agentflow decompose`, the tick
sweep's shared seams, and the provenance ledger.

`directive_queue_mcp/decompose.py` is the pure half (parse marker, compute the
partition, render the checklist); this module owns the impure half: resolving
the target (a directive file or an order slug), enumerating the repo's real
file set via `git ls-files`, writing the `## Sub-tasks`/`## Next steps`
section, and appending one JSONL provenance line per applied pass under
state_dir — never inside the repository.

The verb defaults to a dry-run table; `--apply` writes. Spawning stays the
expand/run side's job — the decomposer only writes ordinary checklist text a
human can edit before anything consumes it.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

#: The verb's queue-actor label for ledger rows (the tick stamps its own).
_ACTOR = "agentflow-decompose"


def _git(repo_root: Path, *args):
    """The lint module's own git seam — timeout, DEVNULL stdin, no console
    window — so `git ls-files` gets the same treatment as every repo probe."""
    from agentflow_loop.directive_lint import _git as lint_git
    return lint_git(Path(repo_root), *args)


def list_files(repo_root) -> list[str] | None:
    """The repo's real file set — `git ls-files` output, repo-relative — or
    None when git cannot answer (a missing .git, a timeout). The partition
    refuses a guessed set: no enumeration, no split."""
    code, out = _git(Path(repo_root), "ls-files")
    if code != 0:
        return None
    return sorted(line.strip() for line in out.splitlines() if line.strip())


def record(settings, rec: dict) -> None:
    """Append one provenance line to `state_dir/decompositions.jsonl`.

    Advisory and append-only, the refused_calls.jsonl discipline: one record
    per applied split or escalation draft naming the rule and the partition
    hash. A state dir that cannot take the line must never turn an otherwise
    successful pass into a failure — the write swallows its own errors."""
    from directive_queue_mcp import decompose as decomp
    try:
        path = Path(settings.state_dir) / decomp.LEDGER
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(rec, sort_keys=True) + "\n")
    except Exception:                                    # noqa: BLE001 - advisory only
        pass


def _candidate_paths(repo_root: Path, target: str):
    """(path, section) guesses for one repo. A `.md` name or a multi-part path
    is a directive (`## Sub-tasks`); a bare slug is an order under docs/orders
    (`## Next steps`) first, then a directive stem."""
    repo_root = Path(repo_root)
    p = Path(target)
    if p.is_absolute() or len(p.parts) > 1:
        yield repo_root / p, "## Sub-tasks"
        if not p.is_absolute() and p.parts[:2] != ("docs", "directives"):
            yield repo_root / "docs" / "directives" / p, "## Sub-tasks"
        return
    name = p.name
    if name.lower().endswith(".md"):
        yield repo_root / "docs" / "directives" / name, "## Sub-tasks"
    else:
        yield repo_root / "docs" / "orders" / f"{name}.md", "## Next steps"
        yield repo_root / "docs" / "directives" / f"{name}.md", "## Sub-tasks"


def _resolve(settings, repo: str | None, target: str):
    """((repo, path, section), error) — the file a decompose run edits."""
    workspace = Path(settings.workspace)
    if repo:
        repo_root = workspace / repo
        if not repo_root.is_dir():
            return None, f"no repo {repo!r} under {workspace}"
        for cand, section in _candidate_paths(repo_root, target):
            if cand.is_file():
                return (repo, cand, section), None
        return None, f"{target!r} not found under {repo}/docs/"
    from directive_queue_mcp import scanner
    found = []
    for repo_root in scanner.discover_repos(workspace):
        for cand, section in _candidate_paths(repo_root, target):
            if cand.is_file():
                found.append((repo_root.name, cand, section))
    if not found:
        return None, f"no directive or order named {target!r} in the workspace"
    if len(found) != 1:
        names = ", ".join(f"{r}/{p.name}" for r, p, _s in found[:4])
        return None, f"{target!r} names {len(found)} files ({names}) — pass --repo"
    return found[0], None


def _parent_depth(text: str):
    """The directive's own Depth row (0 for a top-level or a queue-less order
    file); None when the row exists but does not parse — the partition turns
    that into an ambiguity, never a guessed split."""
    from directive_queue_mcp import queue_block
    state = queue_block.parse(text)
    if state is None:
        return 0
    depth = getattr(state, "depth", 0)
    return depth if isinstance(depth, int) else None


def _table(repo: str, path: Path, part) -> str:
    """The partition table the verb prints: one row per item — title, its
    scope globs, and how many repo files the globs actually claim — then one
    line per ambiguity reason."""
    from directive_queue_mcp import scanner
    rows = [f"{repo}/{scanner.queue_name(path)} — by {part.rule}: "
            f"{len(part.items)} item(s)"]
    for item in part.items:
        rows.append(f"  {item.title}  [{', '.join(item.scope_globs) or '-'}] "
                    f"{len(item.matched)} file(s)"
                    + (f"  after {item.after}" if item.after else ""))
    for reason in part.ambiguous:
        rows.append(f"  AMBIGUOUS: {reason}")
    return "\n".join(rows)


def run(settings, repo: str | None, target: str, *, by=None, apply=False,
        force=False, actor=_ACTOR, now=None, files_fn=None) -> dict:
    """Compute (and optionally write) one directive/order's checklist section.

    Dry-run (default) prints the table and touches nothing. `--apply` splices
    the `## Sub-tasks` — or `## Next steps` on an order — section into the
    body text: clean lines for a clean partition, the all-`[?]` draft for an
    ambiguous one. A section already carrying checked/`→` progress is refused
    unless `--force` — the run's spawned lines are never overwritten silently.
    A `## Decompose` marker in the text wins over `--by`; `--by` is the
    marker-free path, and a bad one is still ambiguous, never a guessed rule.
    """
    from directive_queue_mcp import config as queue_config, decompose as decomp

    found, err = _resolve(settings, repo, target)
    if err:
        return {"error": err}
    repo_name, path, section = found
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return {"error": f"could not read {path}: {exc}"}
    marker = decomp.parse_marker(text)
    if marker is None:
        if not by:
            return {"error": f"{path.name} has no ## Decompose section — pass "
                             f"--by ({', '.join(decomp.RULES)})"}
        malformed = () if by in decomp.RULES else \
            (f"by: {by} is not one of {decomp.RULES}",)
        marker = decomp.DecomposeMarker(by=by if by in decomp.RULES else None,
                                        max=None, kind=None, malformed=malformed)
    files = (files_fn or list_files)(Path(settings.workspace) / repo_name)
    if files is None:
        return {"error": f"git ls-files failed under {repo_name} — cannot "
                         "enumerate the repo, so no split is safe"}
    depth = _parent_depth(text)
    if depth is None:
        part = decomp.Partition(rule=marker.by or "decompose", items=[],
                                ambiguous=["the Depth row is unreadable — "
                                           "never a guessed split"])
    else:
        part = decomp.partition(text, files, marker,
                                max_children=queue_config.queue_max_children(),
                                max_depth=queue_config.queue_max_depth(),
                                parent_depth=depth)
    lines = decomp.emit_lines(part)
    digest = decomp.partition_hash(part)
    out = {"repo": repo_name, "path": str(path), "section": section,
           "rule": part.rule, "partition_hash": digest,
           "children": [item.title for item in part.items],
           "ambiguous": list(part.ambiguous),
           "table": _table(repo_name, path, part)}
    if not apply:
        out["dry_run"] = True
        return out
    if not force and decomp.has_spawned(text, section):
        return {**out, "error": f"{section} already has checked/spawned lines — "
                                "merge the new split in by hand, or pass --force"}
    new_text = decomp.splice(text, lines, ambiguous=part.ambiguous or None,
                             rule=part.rule, section=section)
    try:
        path.write_text(new_text, encoding="utf-8")
    except OSError as exc:
        return {**out, "error": f"could not write {path}: {exc}"}
    record(settings, {"at": (now or datetime.now()).isoformat(timespec="seconds"),
                      "repo": repo_name, "parent": path.name, "rule": part.rule,
                      "partition_hash": digest, "children": out["children"],
                      "ambiguous": out["ambiguous"], "trigger": "verb",
                      "actor": actor})
    out["applied"] = True
    return out
