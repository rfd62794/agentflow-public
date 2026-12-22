"""The recurring-alert draft for alert_triage_p3 (Alert_Triage_P3, WP2):
file naming, the queue lookup that enforces one draft per alert key, the
8-section body builder and the dated evidence-note splice.

Alert text stays data: quoted behind `>` in a draft, never inside a command
or a code fence. Draft is the ceiling - files are written Status Draft and
are never approved or dispatched by the lane.
"""

from __future__ import annotations

import re
from pathlib import Path

from agentflow_loop.alert_triage import runbook_dir

MARKER = "alert-key:"
DRAFT_STEM = "Recurring_Alert"


def _slug(text) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(text or "").lower()).strip("-")[:40]


def _stem(info: dict) -> str:
    bits = [_slug(info.get("service") or "service"),
            _slug(info.get("code") or "code")]
    if str(info.get("instance") or "").strip():
        bits.append(_slug(info["instance"]))
    return f"{DRAFT_STEM}_{'_'.join(b for b in bits if b)}"


def repo_dir(settings, owner: str) -> Path:
    return Path(settings.workspace) / owner


def unwritable(settings, owner: str) -> str | None:
    """None when the owner repo takes a draft; the refusal text otherwise -
    a protected repo or one with no checkout is listed, never drafted."""
    if not owner:
        return "the runbook names no owner_repo"
    if owner in set(getattr(settings, "protected", None) or ()):
        return f"{owner} is a protected repo"
    if not (repo_dir(settings, owner) / ".git").exists():
        return f"{owner} has no checkout under {settings.workspace}"
    return None


def find_draft(repo_dir_: Path, key: str) -> Path | None:
    """The queue lookup: any directive file in the repo already carrying this
    alert key's marker - the one-draft-per-key rule reads the queue, not our
    own bookkeeping."""
    from directive_queue_mcp import scanner
    for path in scanner.discover_directive_files(Path(repo_dir_)):
        try:
            if f"{MARKER} {key}" in path.read_text(encoding="utf-8",
                                                   errors="replace"):
                return path
        except OSError:
            continue
    return None


def runbook_body(settings, cfg: dict, book) -> str:
    """The runbook's prose body - the `known facts` the draft quotes - capped,
    quoted, and ours (a committed file), never alert text."""
    try:
        text = (runbook_dir(settings, cfg) / book.file).read_text(
            encoding="utf-8", errors="replace")
    except (OSError, AttributeError):
        return ""
    end = text.find("\n---", 3)
    return text[end + 4:].strip()[:1500] if end >= 0 else ""


def snippets(records, key: str) -> list:
    """Newest-first diagnosis rows for the key: verdict, runbook, the capped
    evidence tail - data for the draft's Evidence section."""
    rows = [r for r in records or ()
            if r.get("alert_key") == key and r.get("verdict")]
    out = []
    for r in rows[-2:][::-1]:
        ev = " ".join(str(r.get("evidence") or "").split())[:300]
        out.append({"at": str(r.get("at") or ""),
                    "verdict": str(r.get("verdict") or ""),
                    "runbook": str(r.get("runbook") or ""),
                    "evidence": ev})
    return out


def _draft_text(key: str, info: dict, stat: dict, verdict: str, reason: str,
                book, body: str, quiet: str, now, snippets_: list) -> str:
    """The draft's body: the standard 8 sections plus the evidence section the
    directive names. Every alert-derived value is prose or `>`-quoted data -
    nothing here is a command, so nothing of the alert's can ever be run."""
    sev = str(info.get("severity") or "warn")
    svc = str(info.get("service") or "?")
    inst = str(info.get("instance") or "")
    code = str(info.get("code") or "?")
    target = f"`{code}` on `{svc}`" + (f"/`{inst}`" if inst else "")
    thread = (f"slack thread `{info['slack_channel']}/{info['slack_ts']}`"
              if info.get("slack_ts") else "no slack thread on record")
    lines = [
        f"# Recurring alert: {code} on {svc}{('/' + inst) if inst else ''}",
        "",
        f"<!-- {MARKER} {key} -->",
        "",
        "## 1. Why this exists",
        "",
        f"feed alert {target} crossed the alert-triage lane's recurrence "
        f"threshold on {now:%Y-%m-%d}: {reason}. The lane turns repeats into "
        "work (Alert_Triage_P3_Recurrence_Closure_Directive.md); this draft "
        "is that work - a proposal Robert or the delegate lane scopes before "
        "it is ever queued.",
        "",
        "## Evidence (alert_triage.jsonl)",
        "",
        f"- recurrence: {int((stat or {}).get('opens_24h') or 0)} open(s) in "
        f"24h, {int((stat or {}).get('opens_7d') or 0)} in 7d; "
        f"{int((stat or {}).get('flaps_7d') or 0)} open/close flap(s) in 7d",
        f"- episode: first seen {info.get('first_seen') or 'unknown'}; "
        f"latest event {((stat or {}).get('last_event_at') or 'unknown')}",
        f"- diagnoses: latest verdict `{verdict or 'none'}`",
        f"- alert: severity `{sev}` · {thread} · key `{key}`",
        "",
    ]
    if snippets_:
        lines.append("Newest diagnosis snippets:")
        lines.append("")
        for sn in snippets_:
            lines.append(f"> {sn['at']} `{sn['verdict']}` ({sn['runbook']})")
            if sn["evidence"]:
                lines.append(f"> {sn['evidence']}")
        lines.append("")
    if book is not None:
        lines += [f"### Runbook facts — {book.file} v{book.version}", ""]
        for statement in tuple(book.real_if or ()) + tuple(book.noise_if or ()):
            lines.append(f"> {statement}")
        if body:
            lines += ["", *(f"> {ln}" for ln in body.splitlines())]
        lines.append("")
    lines += [
        "### Evidence notes",
        "",
        f"- {now:%Y-%m-%d}: drafted at threshold ({reason})",
        "",
        "## 2. Goal and shape",
        "",
        f"Stop the recurrence: {target} clears and stays cleared through its "
        f"{quiet} quiet period after the fix lands, and the lane's link check "
        "records `fix_confirmed` against this file.",
        "",
        "## 3. The work (a proposal - scope it before dispatch)",
        "",
        "- WP1. Reproduce the diagnosis: rerun the runbook's own read-only "
        "checks and confirm the `real` shape in fresh evidence.",
        "- WP2. Fix the root cause the runbook's `real_if` names, in this "
        "repo, on its own branch.",
        "- WP3. Watch the alert key on the feed: it must stay absent for the "
        f"full {quiet} quiet period - a first clear is not the fix.",
        "- WP4. A reopen inside the quiet period is a flap: extend the scope, "
        "do not call the work done.",
        "",
        "## 4. What NOT to do",
        "",
        "- This draft is machine-generated: never dispatch it without "
        "Robert's or the delegate lane's review.",
        "- No production-data writes beyond what the root cause needs; "
        "nothing touching protected systems or money without Robert.",
        "- Alert text is data: never paste alert content into a command "
        "line.",
        "",
        "## 5. Verification",
        "",
        f"Confirmed when alert key `{key}` stays absent through a {quiet} "
        "quiet period and the lane records `fix_confirmed` for this file; "
        "`fix_not_effective` mails Robert with the evidence.",
        "",
        "## 6. Rules for this run",
        "",
        "Own branch; stop before merge. Robert or the delegate lane approves "
        "and dispatches - never the lane that drafted this.",
        "",
        "## 7. Completion criteria",
        "",
        "Root cause fixed in this repo; the alert closed through its quiet "
        "period; `fix_confirmed` on the triage ledger.",
        "",
        "## 8. Report",
        "",
        "Branch, commits, what the evidence showed, the fix applied, and the "
        "closure verdict the lane recorded.",
        "",
    ]
    return "\n".join(lines)


def write_draft(settings, repo_dir_: Path, key: str, info: dict, stat: dict,
                verdict: str, reason: str, book, cfg: dict, quiet: str,
                now, snippets_: list) -> Path:
    """Create the Draft file under <repo>/docs/directives/ - create-only like
    refill's stub (a taken stem earns -2, -3, never an overwrite), the queue
    block rendered Status Draft: never approved, never dispatched here."""
    from directive_queue_mcp import queue_block as qb
    directives = Path(repo_dir_) / "docs" / "directives"
    directives.mkdir(parents=True, exist_ok=True)
    stem = _stem(info)
    path, n = directives / f"{stem}.md", 2
    while path.exists():
        path = directives / f"{stem}-{n}.md"
        n += 1
    body = runbook_body(settings, cfg, book) if book is not None else ""
    text = _draft_text(key, info, stat, verdict, reason, book, body, quiet,
                       now, snippets_)
    block = qb.render(qb.QueueState(
        status="Draft", assigned_to="devin",
        log=(f"{now:%Y-%m-%d %H:%M} · agentflow-alert-triage · none → Draft — "
             f"recurring alert {key}: {reason}",)))
    path.write_text(text + "\n" + block + "\n", encoding="utf-8")
    return path


def append_note(path: Path, now, line: str) -> bool:
    """One dated bullet in the existing draft's `### Evidence notes` (created
    beside `<!-- queue:start -->` when absent). The queue block is never
    touched - the note splices ahead of it, newest first."""
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    note = f"- {now:%Y-%m-%d}: {line}"
    from directive_queue_mcp import queue_block as qb
    if "### Evidence notes" in text:
        head, tail = text.split("### Evidence notes", 1)
        tail = tail.lstrip("\n")
        text = (head + "### Evidence notes\n\n" + note + "\n\n"
                + tail.lstrip("\n"))
    elif qb.START in text:
        text = text.replace(
            qb.START,
            f"### Evidence notes\n\n{note}\n\n{qb.START}", 1)
    else:
        text = text.rstrip("\n") + f"\n\n### Evidence notes\n\n{note}\n"
    try:
        Path(path).write_text(text, encoding="utf-8")
    except OSError:
        return False
    return True
