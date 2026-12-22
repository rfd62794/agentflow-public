"""`eval template suggest`: the reporting half of template_candidates.

Split out of template_candidates.py to bring that module back under the
architecture ratchet's 600-line ceiling (test_architecture's shrink-only
size guard - the baseline may shrink, never grow). Everything here is
read-only reporting over the same ledgers: `suggest` ranks the template
sections the last WINDOW_DAYS days of two-strike deaths and scope-crept
judge verdicts named, `suggest_tools` does the same for the MCP tool
docstrings the refused-call ledger named. Lists for Robert to edit from,
never rewrites - no model call anywhere in this module.

The names are re-exported from template_candidates so `tc.suggest` and
`tc.suggest_tools` keep resolving for callers and test patches; the
`eval template suggest` verbs themselves stay in template_candidates
with register and gate. template_candidates is imported lazily inside
the functions - never at module top - so the two modules cannot
deadlock each other at import time whichever loads first.
"""

from __future__ import annotations

import re
from collections import Counter
from datetime import datetime, timedelta

_HEADING_RE = re.compile(r"(?m)^##\s+(.+?)\s*$")
_NUMBERED_RE = re.compile(r"^\d+\.\s*")
_PARENS_RE = re.compile(r"\s*\(.*?\)\s*$")


def _sections(template_text: str) -> list[str]:
    """The template's ## headings as matchable names: '## 2. Scope' -> 'Scope',
    '## 5. Next phase (self-progression)' -> 'Next phase'. The queue block's
    `## Queue` heading is stripped first - it is plumbing, not a section an
    author edits."""
    from directive_queue_mcp import queue_block
    text = queue_block.block_pattern(queue_block.START, queue_block.END).sub(
        "", template_text)
    names = []
    for heading in _HEADING_RE.findall(text):
        name = _PARENS_RE.sub("", _NUMBERED_RE.sub("", heading)).strip()
        if name and name not in names:
            names.append(name)
    return names


def _row_dt(row: dict) -> datetime | None:
    for key in ("at", "ts", "started", "ended", "date"):
        try:
            dt = datetime.fromisoformat(str(row.get(key) or "").strip())
        except (TypeError, ValueError):
            continue
        return dt.replace(tzinfo=None) if dt.tzinfo is not None else dt
    return None


def _row_text(row: dict) -> str:
    return " ".join(str(v) for v in row.values() if isinstance(v, str))


def suggest(deaths, judge_rows, human_signal, *, k: int = 3, now=None,
            sections: list[str] | None = None) -> list[dict]:
    """The template sections most often named in the last 30 days of
    scope-crept judge verdicts and two-strike deaths, with counts.

    - `deaths`: death_events.jsonl-shaped rows. Only "two-strike" rows count -
      a directive that died twice in the window points at an interface that
      failed it twice, not a flake.
    - `judge_rows`: judge.jsonl-shaped rows; only scope == "crept" rows count.
    - `human_signal`: reviewer send-back-shaped rows; any in-window row counts.

    Returns up to k `{section, count, deaths, judge, human}` dicts ranked by
    count - a list for Robert to edit from, never a rewrite.
    """
    from agentflow_loop import template_candidates as _tc
    now = (now or datetime.now()).replace(tzinfo=None)
    cutoff = now - timedelta(days=_tc.WINDOW_DAYS)

    def in_window(row) -> bool:
        dt = _row_dt(row)
        return dt is None or dt >= cutoff

    recent_deaths = [r for r in deaths if in_window(r)]
    strikes = {key for key, n in Counter(
        str(r.get("directive") or r.get("file") or "") for r in recent_deaths
    ).items() if key and n >= 2}
    scored = (("deaths", [r for r in recent_deaths
                          if str(r.get("directive") or r.get("file") or "") in strikes]),
              ("judge", [r for r in judge_rows
                         if str(r.get("scope") or "") == "crept" and in_window(r)]),
              ("human", [r for r in human_signal if in_window(r)]))
    if sections is None:
        try:
            sections = _sections(_tc.live_template_path().read_text(encoding="utf-8"))
        except OSError:
            sections = []
    matchers = [(name, re.compile(r"(?i)\b" + re.escape(name) + r"\b"))
                for name in sections]
    tally: dict[str, dict[str, int]] = {
        name: {"deaths": 0, "judge": 0, "human": 0} for name in sections}
    for source, rows in scored:
        for row in rows:
            text = _row_text(row)
            for name, rx in matchers:
                if rx.search(text):
                    tally[name][source] += 1
    out = [{"section": name, "count": sum(parts.values()), **parts}
           for name, parts in tally.items() if sum(parts.values())]
    out.sort(key=lambda d: (-d["count"], d["section"]))
    return out[:k]


def suggest_tools(refusal_rows, *, tools: dict | None = None, now=None
                  ) -> list[dict]:
    """The MCP tools ranked by refused calls naming them in the last 30 days.

    `refusal_rows` are refused_calls.jsonl-shaped dicts (a `tool` field - a
    fallback row's None is skipped - and an `at`/`ts` timestamp; an
    unparseable timestamp counts as in-window). `tools` maps a tool name to
    its docstring's first line; unknown names still rank. Returns
    `{tool, count, doc}` dicts by count - which docstrings to edit, never an
    edit.
    """
    from agentflow_loop import template_candidates as _tc
    now = (now or datetime.now()).replace(tzinfo=None)
    cutoff = now - timedelta(days=_tc.WINDOW_DAYS)
    counts = Counter()
    for row in refusal_rows:
        if not isinstance(row, dict):
            continue
        tool = str(row.get("tool") or "").strip()
        dt = _row_dt(row)
        if tool and (dt is None or dt >= cutoff):
            counts[tool] += 1
    tools = tools or {}
    out = [{"tool": name, "count": n,
            "doc": str(tools.get(name) or "").strip()}
           for name, n in counts.items()]
    out.sort(key=lambda d: (-d["count"], d["tool"]))
    return out


def _tool_docs() -> dict:
    """{tool name: its description's first line} from the live FastMCP
    registry (directive_queue_mcp.server) - the text an agent reads. {} on
    any import/version failure: the ranking still reports names."""
    try:
        import asyncio
        from directive_queue_mcp.server import mcp
        lister = getattr(mcp, "list_tools", None) or mcp.get_tools
        tools = asyncio.run(lister())
        items = tools.values() if isinstance(tools, dict) else tools
        out = {}
        for tool in items:
            desc = str(getattr(tool, "description", None) or "").strip()
            out[tool.name] = desc.splitlines()[0] if desc else ""
        return out
    except Exception:                                                  # noqa: BLE001
        return {}
