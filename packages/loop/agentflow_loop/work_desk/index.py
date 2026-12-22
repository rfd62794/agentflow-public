"""Purpose line and theme per repo, from the sources the harness already keeps.

Purpose: the workspace's `Agents/REPOS.md` index row, else the first prose line of the repo's
README.md / AGENTS.md. Theme, first match wins:

    1. a `theme:` field on the repo's entry in the install's board file (projects.yaml)
    2. `[work_desk.themes]` in agentflow.toml, a `repo = "Theme"` mapping
    3. the REPOS.md section heading the repo is listed under
    4. "Other"
"""

from __future__ import annotations

import re
from pathlib import Path

OTHER = "Other"
_MAX_PURPOSE = 180
_ROW_START = re.compile(r"^\|\s*`([^`]+)`\s*\|")


def _clean(text: str) -> str:
    text = re.sub(r"\*\*|`", "", text)
    text = re.sub(r"\s+", " ", text).strip().rstrip("|").strip()
    return text if len(text) <= _MAX_PURPOSE else text[:_MAX_PURPOSE - 1].rstrip() + "..."


def parse_repos_md(text: str | None) -> dict[str, tuple[str, str]]:
    """{repo: (what it is, section heading)} from REPOS.md. A table row may wrap onto the
    next lines (a row ends at the line that ends with `|`), and the first row for a name
    wins. Absent or empty text is {}."""
    out: dict[str, tuple[str, str]] = {}
    heading, row, name = "", [], ""
    for line in (text or "").splitlines():
        if not row and line.startswith("## "):
            heading = line[3:].strip()
            continue
        if not row:
            m = _ROW_START.match(line)
            if not m:
                continue
            name, row = m.group(1), [line[m.end():]]
        else:
            row.append(line)
        if line.rstrip().endswith("|"):
            what = _clean(" ".join(row))
            out.setdefault(name, (what, heading))
            row, name = [], ""
    return out


def first_prose_line(text: str | None) -> str:
    """The first line of a README/AGENTS file that is neither a heading, a rule nor a list
    marker line - the cheapest honest 'what is this' when the index has no row."""
    for line in (text or "").splitlines():
        s = line.strip()
        if not s or s.startswith(("#", "---", "===", "<", "|", "```", "!")):
            continue
        s = s.lstrip("-*> ").strip()
        if len(s) > 12:
            return _clean(s)
    return ""


def board_themes(board_text: str | None) -> dict[str, str]:
    """{folder name: theme} from `theme:` fields in a projects.yaml. Raises ValueError on a
    board that is not readable YAML so the collector can record a finding; an absent board
    or one with no theme fields is {}."""
    if not board_text:
        return {}
    from ruamel.yaml import YAML
    try:
        data = YAML(typ="safe").load(board_text)
    except Exception as exc:                                         # noqa: BLE001
        raise ValueError(f"board file is not valid YAML: {type(exc).__name__}") from exc
    out: dict[str, str] = {}
    projects = data.get("projects") if isinstance(data, dict) else None
    for proj in projects if isinstance(projects, list) else []:
        theme = proj.get("theme") if isinstance(proj, dict) else None
        if not isinstance(theme, str) or not theme.strip():
            continue
        folders = {str(r) for r in (proj.get("repos") or []) if isinstance(r, str)}
        for key in ("path", "repo"):
            if isinstance(proj.get(key), str):
                folders.add(proj[key].replace("\\", "/").rstrip("/").split("/")[-1])
        if isinstance(proj.get("name"), str):
            folders.add(proj["name"])
        for folder in folders:
            out.setdefault(folder, theme.strip())
    return out


def purpose_for(name: str, repo_path: Path, index: dict, read_text) -> str:
    if name in index and index[name][0]:
        return index[name][0]
    for doc in ("README.md", "AGENTS.md"):
        line = first_prose_line(read_text(repo_path / doc))
        if line:
            return line
    return ""


def theme_for(name: str, *, board: dict[str, str], config_map: dict, index: dict) -> str:
    if board.get(name):
        return board[name]
    mapped = config_map.get(name) if isinstance(config_map, dict) else None
    if isinstance(mapped, str) and mapped.strip():
        return mapped.strip()
    heading = index.get(name, ("", ""))[1]
    return heading or OTHER
