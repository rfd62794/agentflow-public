"""resurface's report IO and the doctor `resurface:` block
(Resurface_Lost_Work_Janitor_Directive).

Split from janitor_resurface.py under the 600-line source ratchet - the same
move janitor_queue_unclog_report and queue_state.py made. The kind owns the
class table; this module owns where the report lands and how doctor renders
it - doctor reads the saved report only, never walks the workspace live.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

STATE_DIR = "resurface"                  # under <state_dir>/janitor/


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
        tmp.write_text(json.dumps(data, indent=1, sort_keys=True),
                       encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def load_state(settings) -> dict:
    return load_json(state_dir(settings) / "state.json")


def load_report(settings) -> dict:
    return load_json(report_path(settings))


def age_s(now, value) -> float | None:
    """Seconds between now and an iso stamp (None unreadable); aware/naive
    pairs compare naive-local - disk_guard._age_s's rule."""
    try:
        then = datetime.fromisoformat(str(value))
        return (now.replace(tzinfo=None) - then.replace(tzinfo=None)).total_seconds()
    except (TypeError, ValueError, AttributeError):
        return None


def _clean(text) -> str:
    return str(text or "").replace("|", "/")[:160]


def render_markdown(report: dict) -> str:
    """The report.md body: one row per found item in class-table order
    (the caller's sort), then the queue_followup block."""
    rows = [r for r in (report.get("rows") or []) if isinstance(r, dict)]
    lines = [f"# resurface report - {report.get('ts', '')}",
             f"apply={'on' if report.get('apply') else 'off'}; "
             f"{len(rows)} item(s), {int(report.get('actions', 0))} action(s)",
             "", "| Class | Item | Age | Action | Evidence |",
             "|---|---|---|---|---|"]
    for r in rows:
        age = r.get("age")
        age_txt = f"{float(age) / 24:.1f}d" if isinstance(age, (int, float)) \
            and not isinstance(age, bool) else "-"
        ref = r.get("ref") or r.get("path") or ""
        lines.append(f"| {r.get('class')} | {r.get('repo')}/{_clean(ref)} "
                     f"| {age_txt} | {_clean(r.get('action'))} "
                     f"| {_clean(r.get('evidence'))} |")
    follow = report.get("queue_followup") or []
    if follow:
        lines += ["", "## queue_followup (the beat owns the row move)"]
        lines += [f"- {_clean(f)}" for f in follow]
    return "\n".join(lines) + "\n"


def save_report(settings, report: dict) -> None:
    try:
        save_json(report_path(settings), report)
        (report_path(settings).with_suffix(".md")).write_text(
            render_markdown(report), encoding="utf-8")
    except (OSError, TypeError, AttributeError):
        pass


def doctor_checks(settings, *, now=None) -> list[tuple[bool, str]]:
    """The `resurface:` block - rendered from the saved report only; doctor
    never walks the workspace live. A missing report is ok, never a fail."""
    from agentflow_loop import janitor_resurface_facts as facts
    if getattr(settings, "state_dir", None) is None:
        return [(True, "resurface: no state_dir configured")]
    data = load_report(settings)
    if not data:
        return [(True, "resurface: no report yet - run "
                 "`agentflow janitor --kind resurface`")]
    rows = [r for r in data.get("rows") or [] if isinstance(r, dict)]
    ts = str(data.get("ts") or "unknown time")
    apply_txt = "on" if data.get("apply") else "off"
    stale = ""
    now = now or datetime.now().astimezone()
    age = age_s(now, data.get("ts"))
    if age is not None and age > 86400:
        stale = f" [stale: {int(age // 3600)}h ago]"
    counts: dict[str, int] = {}
    for r in rows:
        counts[str(r.get("class"))] = counts.get(str(r.get("class")), 0) + 1
    tally = ", ".join(f"{k} {counts[k]}"
                      for k in facts.CLASSES if k in counts)
    lines = [(True, f"resurface: {len(rows)} item(s) censused {ts} "
              f"(apply={apply_txt}){stale}" + (f" - {tally}" if tally else ""))]
    for line in (data.get("queue_followup") or [])[:5]:
        lines.append((False, f"resurface: queue followup - {line}"))
    extra = len(data.get("queue_followup") or []) - 5
    if extra > 0:
        lines.append((False, f"resurface: ... and {extra} more queue followups"))
    failed = [r for r in rows
              if str(r.get("action") or "").startswith(("moved", "push failed"))]
    for r in failed[:3]:
        lines.append((False, f"resurface: {r.get('repo')}/{_clean(r.get('ref'))} "
                      f"{r.get('class')} - {_clean(r.get('action'))}"))
    return lines
