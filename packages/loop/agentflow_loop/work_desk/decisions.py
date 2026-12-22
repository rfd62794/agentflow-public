"""Open and decided items from the tracked `docs/work_desk/decisions.toml`.

    [[decision]]
    id         = "example-1"          # required, unique
    title      = "One line"           # required
    detail     = "Why it matters"     # optional
    urgency    = "normal"             # critical | high | normal | low   (default normal)
    status     = "open"               # open | decided | done            (default open)
    decided_on = "2026-12-03"         # YYYY-MM-DD, for decided / done
    links      = ["docs/notes/x.md"]  # free-text references; shown as text, never fetched

A missing, unreadable or malformed file is reported as findings and an empty list; one bad
entry is skipped with a finding and never hides the rest."""

from __future__ import annotations

import re
import tomllib
from datetime import date

from .model import URGENCY_ORDER, Decision, Finding

STATUSES = ("open", "decided", "done")
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _entry(raw, seen: set, idx: int) -> tuple[Decision | None, str | None]:
    if not isinstance(raw, dict):
        return None, f"entry {idx} is not a table"
    ident, title = raw.get("id"), raw.get("title")
    if not isinstance(ident, str) or not _ID.match(ident):
        return None, f"entry {idx}: id must be a short slug (letters, digits, . _ -)"
    if ident in seen:
        return None, f"entry '{ident}': duplicate id"
    if not isinstance(title, str) or not title.strip():
        return None, f"entry '{ident}': title is required"
    urgency = raw.get("urgency", "normal")
    status = raw.get("status", "open")
    # Type-check before any membership test: a TOML array/table is unhashable and `in` on a
    # dict would raise TypeError, which must stay a finding, never a crash.
    if not isinstance(urgency, str):
        return None, f"entry '{ident}': urgency must be a string"
    if not isinstance(status, str):
        return None, f"entry '{ident}': status must be a string"
    if urgency not in URGENCY_ORDER:
        return None, f"entry '{ident}': urgency '{urgency}' is not one of {sorted(URGENCY_ORDER)}"
    if status not in STATUSES:
        return None, f"entry '{ident}': status '{status}' is not one of {list(STATUSES)}"
    decided_on = raw.get("decided_on", "")
    if isinstance(decided_on, date):
        decided_on = decided_on.isoformat()
    if not isinstance(decided_on, str):
        return None, f"entry '{ident}': decided_on must be a date or a YYYY-MM-DD string"
    links = raw.get("links", [])
    if not isinstance(links, list) or any(not isinstance(x, str) for x in links):
        return None, f"entry '{ident}': links must be a list of strings"
    detail = raw.get("detail", "")
    if not isinstance(detail, str):
        return None, f"entry '{ident}': detail must be a string"
    seen.add(ident)
    return Decision(ident, title.strip(), detail.strip(), urgency, status, decided_on, links), None


def parse(text: str | None, where: str = "decisions") -> tuple[list[Decision], list[Finding]]:
    if text is None:
        return [], [Finding(where, "info", "decisions file not found - no open decisions shown")]
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        return [], [Finding(where, "warn", f"decisions file is malformed TOML: {exc}")]
    items = data.get("decision", [])
    if not isinstance(items, list):
        return [], [Finding(where, "warn", "decisions file: `decision` must be an array of tables")]
    out, findings, seen = [], [], set()
    for idx, raw in enumerate(items, 1):
        dec, problem = _entry(raw, seen, idx)
        if problem:
            findings.append(Finding(where, "warn", f"decisions file: {problem}"))
        elif dec:
            out.append(dec)
    return out, findings
