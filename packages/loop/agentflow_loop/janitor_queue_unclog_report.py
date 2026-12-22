"""queue_unclog's state/report IO and the doctor `unclog:` block
(Queue_Unclog_Janitor_Directive).

Split from janitor_queue_unclog.py under the 600-line source ratchet - the
same move queue_state.py and death_facts.py made. Everything below is file
shape, not classification: the kind owns the class table; this module owns
where the report and per-row state land and how doctor renders them.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

STATE_DIR = "queue_unclog"                 # under <state_dir>/janitor/


def state_dir(settings) -> Path:
    return Path(settings.state_dir) / "janitor" / STATE_DIR


def report_path(settings) -> Path:
    return state_dir(settings) / "report.json"


def load_json(path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return dict(data) if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_json(path, data: dict) -> None:
    try:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def load_state(settings) -> dict:
    return load_json(state_dir(settings) / "state.json")


def age_s(now, value) -> float | None:
    """Seconds between now and an iso stamp (None unreadable); aware/naive
    pairs compare naive-local - disk_guard._age_s's rule."""
    try:
        then = datetime.fromisoformat(str(value))
        return (now.replace(tzinfo=None) - then.replace(tzinfo=None)).total_seconds()
    except (TypeError, ValueError, AttributeError):
        return None


def render_markdown(rows: list, apply: bool, now) -> str:
    """The report.md body: one row per Blocked directive, class-table order
    (the caller's sort)."""
    def clean(text):
        return str(text or "").replace("|", "/")[:160]
    lines = [f"# queue_unclog report - {now.isoformat(timespec='seconds')}",
             f"apply={'on' if apply else 'off'}; {len(rows)} Blocked row(s)",
             "", "| Class | Row | Action | Reason |", "|---|---|---|---|"]
    for r in rows:
        lines.append(f"| {r.get('class')} | {r.get('repo')}/{r.get('file')} "
                     f"| {clean(r.get('action'))} | {clean(r.get('reason'))} |")
    return "\n".join(lines) + "\n"


def doctor_checks(settings, *, now=None) -> list[tuple[bool, str]]:
    """The `unclog:` block - rendered from the saved report only; doctor never
    walks the queue live. A missing report is ok, never a fail."""
    from agentflow_loop import janitor_queue_unclog
    if getattr(settings, "state_dir", None) is None:
        return [(True, "unclog: no state_dir configured")]
    data = load_json(report_path(settings))
    if not data:
        return [(True, "unclog: no report yet - run "
                 "`agentflow janitor --kind queue_unclog`")]
    rows = [r for r in data.get("rows") or [] if isinstance(r, dict)]
    ts = str(data.get("ts") or "unknown time")
    apply_txt = "on" if data.get("apply") else "off"
    stale = ""
    now = now or datetime.now().astimezone()
    age = age_s(now, data.get("ts"))
    if age is not None and age > 86400:
        stale = f" [stale: {int(age // 3600)}h ago]"
    escalated = [r for r in rows
                 if str(r.get("action") or "").startswith("escalate")]
    counts: dict[str, int] = {}
    for r in rows:
        counts[str(r.get("class"))] = counts.get(str(r.get("class")), 0) + 1
    tally = ", ".join(f"{k} {counts[k]}"
                      for k in janitor_queue_unclog.CLASSES if k in counts)
    head = (f"unclog: {len(rows)} Blocked row(s) triaged {ts} "
            f"(apply={apply_txt}){stale}")
    lines = [(True, head + (f" - {tally}" if tally else ""))]
    if escalated:
        names = ", ".join(f"{r.get('repo')}/{r.get('file')}:{r.get('class')}"
                          for r in escalated[:5])
        lines.append((False, f"unclog: {len(escalated)} row(s) escalated, "
                      f"needs human: {names} - see docs/queue-unclog-janitor.md"))
    return lines
