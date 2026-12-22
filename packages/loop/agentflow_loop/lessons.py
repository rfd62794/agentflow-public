"""Lessons in the prompt: past silver rows rendered into a free/SWE-2 dispatch.

docs/superpowers/specs/2026-09-25-model-economics.md §7a. Most free-lane/SWE-2
failures are harness failures - the same refused command a previous run on
similar work already hit - and the silver export (`agentflow eval rows`) records
each refusal verbatim. `lessons_for` renders the most similar past attempts as
prompt lines so the next dispatch sees them before repeating them. Retrieval is
deterministic (same repo, touched `packages/<name>` tokens, token-set Jaccard) -
the spec is explicit: no embeddings service, no new dependency.

Cheap by contract: the only store touched is the already-exported
`<state_dir>/evals/silver.jsonl`, re-read fresh per call. `silver.rows()`
re-derives every attempt from git and sessions.db - real cost on every launch -
so it is never called here; a missing or empty export returns "" and adds
nothing to the prompt.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import free_run, silver

_WORD = re.compile(r"[a-z0-9]+")
_TITLE = re.compile(r"^#[^\n]*", re.MULTILINE)

#: Outcomes that outrank a clean row at the same rank tier - and only when the
#: row actually carries what failed (a refused command or a named cause).
_FAILURE_OUTCOMES = ("blocked", "killed")


def default_seams() -> SimpleNamespace:
    """The one outside-world path this module reads: the last silver export,
    resolved the same way `agentflow eval rows` resolves its default --out."""
    from agentflow_loop import eval_run
    return SimpleNamespace(silver_path=eval_run._state_dir() / "evals" / "silver.jsonl")


def _read_rows(path: Path) -> list[dict]:
    """The exported rows, or [] - a missing, empty or half-written file is no
    lessons, never an error."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    rows = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _scope_lines(text: str) -> list[str]:
    """The raw lines inside a directive's Scope section - the same section walk
    free_run.scope_files does, keeping the prose rather than extracting paths."""
    lines = []
    in_scope = in_fence = False
    for line in (text or "").splitlines():
        if free_run._FENCE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            if in_scope:
                lines.append(line)
            continue
        if free_run._HEADING.match(line):
            if in_scope:
                break
            in_scope = bool(free_run._SCOPE_HEAD.match(line))
            continue
        if in_scope:
            lines.append(line)
    return lines


def _title(text: str) -> str:
    match = _TITLE.search(text or "")
    return match.group(0) if match else ""


def _words(text: str) -> set[str]:
    return set(_WORD.findall((text or "").lower()))


def _packages(paths) -> set[str]:
    """The `packages/<name>` tokens a list of repo-relative scope paths touches."""
    out = set()
    for path in paths:
        segs = str(path).replace("\\", "/").split("/")
        if "packages" in segs:
            i = segs.index("packages")
            if i + 1 < len(segs):
                out.add(segs[i + 1])
    return out


def _candidate_text(root: Path, row: dict) -> str | None:
    """The attempt's own directive text from the live checkout (for its Scope
    tokens); None when it cannot be read."""
    repo, name = row.get("repo"), row.get("directive")
    if not repo or not name:
        return None
    try:
        return (root / str(repo) / "docs" / "directives" / str(name)).read_text(
            encoding="utf-8", errors="replace")
    except OSError:
        return None


def _is_failure(row: dict) -> bool:
    return (row.get("outcome") in _FAILURE_OUTCOMES
            and bool(row.get("refused") or row.get("cause")))


def _render(row: dict) -> str | None:
    """One lesson line drawn verbatim from the row's own fields - the words after
    the dash are the row's refused[].reason or its scorecard cause, never
    authored here. None when the row holds nothing to teach."""
    label = f"{row.get('repo')}/{row.get('directive')}"
    refused = row.get("refused") or []
    if refused:
        first = refused[0] if isinstance(refused[0], dict) else {}
        command = str(first.get("command") or "")[:silver.MAX_COMMAND_CHARS]
        why = str(first.get("reason") or row.get("cause") or "")
        if command and why:
            detail = f"`{command}` - {why}"
        else:
            detail = f"`{command}`" if command else why
        return f"Refused (`{label}`): {detail}" if detail else f"Refused (`{label}`)"
    outcome = str(row.get("outcome") or "")
    cause = str(row.get("cause") or "")
    if outcome in _FAILURE_OUTCOMES:
        return f"{outcome.capitalize()} (`{label}`): {cause}" if cause else None
    if row.get("accepted"):
        return f"Done (`{label}`): reached Review, accepted"
    return None


def lessons_for(directive_repo: str, directive_text: str, workspace_root, *,
                limit: int = 5, max_chars: int = 1500, seams=None) -> str:
    """The rendered lessons block for a dispatch on similar work, or "".

    Ranking, most similar first: same `repo`, then overlap of the
    `packages/<name>` tokens each directive's own Scope section names (extracted
    with free_run.scope_files), then token-set Jaccard over title + scope prose.
    Within an equal rank a blocked/killed row carrying a refused command or a
    cause outranks a clean one - a past failure is worth more than a past
    success. Rendering stops at `limit` rows or `max_chars`, whichever comes
    first, dropping a lesson entirely rather than half-rendering it.
    """
    seams = seams or default_seams()
    rows = _read_rows(Path(seams.silver_path))
    if not rows:
        return ""
    root = Path(workspace_root)
    q_pkgs = _packages(free_run.scope_files(directive_text, root / directive_repo))
    q_words = _words(_title(directive_text) + " " + " ".join(_scope_lines(directive_text)))

    scored = []
    for row in rows:
        text = _candidate_text(root, row)
        if text is not None:
            c_pkgs = _packages(free_run.scope_files(text, root / str(row.get("repo"))))
            c_words = _words(_title(text) + " " + " ".join(_scope_lines(text)))
        else:
            c_pkgs = set()
            c_words = _words(str(row.get("directive") or "").replace("_", " "))
        union = q_words | c_words
        rank = (1 if str(row.get("repo") or "") == str(directive_repo) else 0,
                len(q_pkgs & c_pkgs),
                len(q_words & c_words) / len(union) if union else 0.0,
                1 if _is_failure(row) else 0)
        scored.append((rank, row))
    scored.sort(key=lambda item: item[0], reverse=True)

    lines, total = [], 0
    for _rank, row in scored:
        if len(lines) >= limit:
            break
        line = _render(row)
        if line is None:
            continue
        extra = len(line) + (1 if lines else 0)     # the '\n' joining lines
        if total + extra > max_chars:
            break
        lines.append(line)
        total += extra
    return "\n".join(lines)
