"""The ramp's emit half: prediction rows + stage-aware artifacts.

free_fill's store seam routes through serve() here: the served/ note is
written exactly like scheduler._store_default always wrote it (a
workload-tagged item names the ramp stage in the same header line), and a
workload-tagged item that produced a claim gets its prediction row in
free_outcomes.jsonl. Everything gated/autonomous does reads the ledger back
downstream - emit itself stays advisory-shaped.

The two non-fill workloads live at call sites: eval-digest is a once-a-day
summarize emitted through the fill's drafts stage; mail-draft is the
loop-side seam (mail_send) that drafts an outbound body before the real send.
Both record through the same ledger discipline, and neither path raises: a
dead free lane is no draft, never a dead beat.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta
from pathlib import Path

from agentflow_free import outcomes, scheduler
from agentflow_loop import free_fewshot, free_shadow_review, human_signal

_DEATH_LABELS = (
    "refused_confirmation", "daily_quota", "precheck_timeout",
    "sandbox_denied_merge", "prepush_hook_death", "stale_tracking_branch",
    "stale_base_conflict", "uncommitted_at_death", "unknown")

_VERDICT_RE = re.compile(r"VERDICT:\s*(PASS|FLAG)", re.I)

#: The escalation directive's recurrence rule, read locally until
#: priority_maintenance lands: a signature seen on this many distinct
#: directives inside RECUR_WINDOW_S earns a skeletal fix draft.
RECUR_MIN_DIRECTIVES = 2
RECUR_WINDOW_S = 86400

SKELETAL_PROMPT = (
    "A recurring dispatch death signature needs a fix draft. Write a skeletal "
    "fix directive: a one-line cause, the fix steps and a clean title. "
    "Advisory - a human reviews it before it ever queues.\n\n"
    "Signature: {sig}\nRecent deaths:\n{evidence}")

DIGEST_PROMPT = (
    "Summarize today's eval trials and dispatch failure causes into a short "
    "digest: per-model pass/fail counts, per-config totals, one line per "
    "failure cause. Advisory - a human reads it.\n\n"
    "Evals:\n{evals}\n\nFailures:\n{causes}")

MAIL_PROMPT = (
    "Draft a shorter version of this outbound note - same content, tighter. "
    "Reply with the draft only. Advisory - a human decides what sends.\n\n{body}")


def _outcomes_path(settings):
    from agentflow_loop import free_ramp
    return free_ramp._outcomes_path(settings)


def _write_note(settings, now: datetime, stage: str, key: str, text, meta,
                ramp_stage: str = "advisory") -> None:
    """scheduler._store_default's note, verbatim - the ramp stage named in the
    same header line for tagged items."""
    state_dir = getattr(settings, "state_dir", None)
    if state_dir is None:
        return
    folder = Path(state_dir) / "free" / "served"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{now:%Y-%m-%d}-{stage}-{scheduler._safe(key)}.md"
    model = (meta or {}).get("model") or "-"
    path.write_text(f"# {stage}: {key} ({now.isoformat()}) "
                    f"- {ramp_stage}, free lane, model {model}\n\n{text}\n",
                    encoding="utf-8")


def _claim(workload: str, text) -> str:
    """The structured claim a prediction row carries: review-triage's
    PASS/FLAG verdict, blocked-classify's death label, the draft workloads'
    body hash (the joiner compares it against what eventually shipped)."""
    text = str(text or "")
    if workload == "review-triage":
        m = _VERDICT_RE.search(text)
        return m.group(1).upper() if m else "other"
    if workload in ("shadow-review", "shadow-review-ac"):
        return free_shadow_review.claim(text)
    if workload == "blocked-classify":
        first = (text.splitlines() or [""])[0]
        for label in _DEATH_LABELS:
            if label in first:
                return label
        return "unknown"
    return f"sha256:{hashlib.sha256(text.encode('utf-8')).hexdigest()}"


def serve(settings, now: datetime, stage: str, item: dict, ok: bool,
          text, meta) -> None:
    """The fill's store seam: the advisory served note, then a prediction row
    for a workload-tagged item that produced a claim. A failed ask still gets
    its note - exactly like scheduler._store_default - and records none."""
    from agentflow_loop import free_ramp
    workload = str(item.get("workload") or "")
    ramp_stage = free_ramp.stage_for(settings, workload) if workload else "advisory"
    _write_note(settings, now, stage, scheduler._key(stage, item), text, meta,
                ramp_stage)
    if not workload or not ok:
        return
    try:
        fewshot = int((meta or {}).get("fewshot") or 0)
    except (TypeError, ValueError):
        fewshot = 0
    try:
        outcomes.record_prediction(
            _outcomes_path(settings), workload=workload,
            id=str(item.get("id") or f"{workload}:{scheduler._key(stage, item)}"),
            prediction=_claim(workload, text),
            model=(meta or {}).get("model"),
            provider=(meta or {}).get("provider"), at=now,
            fewshot=fewshot,
            # input_head is new prompt data at rest - the retrieval corpus -
            # so it lands only while [free] fewshot is enabled; off records
            # the row with fewshot: 0 and no head.
            input_head=(free_fewshot.input_head(
                str(item.get("prompt") or ""),
                secrets_file=getattr(settings, "secrets_file", None))
                if free_fewshot.enabled(settings) else None))
    except Exception:                                   # noqa: BLE001
        pass


# ---- skeletal-draft -----------------------------------------------------------


def _jsonl(path) -> list:
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except (OSError, TypeError):
        return []
    out = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def _death_events(settings) -> list:
    try:
        from agentflow_loop import headless
        return _jsonl(headless._death_dir() / "death_events.jsonl")
    except Exception:                                   # noqa: BLE001
        return []


def _recurring(events: list, now: datetime) -> dict:
    """signature -> [recent notes], for signatures that hit
    RECUR_MIN_DIRECTIVES distinct directives inside RECUR_WINDOW_S."""
    out: dict[str, list] = {}
    grouped: dict[str, list] = {}
    for ev in events:
        try:
            at = datetime.fromisoformat(str(ev.get("at") or ""))
        except (TypeError, ValueError):
            continue
        then = now.replace(tzinfo=None) if at.tzinfo is None else now
        if (then - at).total_seconds() > RECUR_WINDOW_S:
            continue
        sig = str(ev.get("signature") or "")
        if sig:
            grouped.setdefault(sig, []).append(ev)
    for sig, evs in grouped.items():
        if len({str(e.get("directive") or "") for e in evs}) >= RECUR_MIN_DIRECTIVES:
            out[sig] = [str(e.get("note") or sig) for e in evs][-3:]
    return out


def _fix_exists(directives, sig: str) -> bool:
    slug = str(sig or "").lower()
    for d in directives:
        name = Path(str(getattr(d, "path", "") or "")).name.lower()
        if f"death-class-{slug}" in name.replace("_", "-"):
            return True
    return False


def skeletal_items(settings, now: datetime, directives) -> list:
    """skeletal-draft's emit: one draft item per recurring death signature,
    deduped against pending predictions and already-drafted fix files."""
    path = _outcomes_path(settings)
    try:
        pending = {str(r.get("id") or "")
                   for r in outcomes.pending(path, "skeletal-draft")}
    except Exception:                                   # noqa: BLE001
        pending = set()
    out = []
    for sig, evidence in _recurring(_death_events(settings), now).items():
        if _fix_exists(directives, sig):
            continue
        if any(pid.startswith(f"skeletal-draft:{sig}:") for pid in pending):
            continue
        out.append({"key": f"skeletal:{sig}", "kind": "draft",
                    "workload": "skeletal-draft",
                    "id": f"skeletal-draft:{sig}:{now.date().isoformat()}",
                    "prompt": SKELETAL_PROMPT.format(
                        sig=sig, evidence="\n".join(evidence))})
    return out


# ---- eval-digest --------------------------------------------------------------


def _eval_rows_today(settings, day: str) -> list:
    path = Path(getattr(settings, "state_dir", "") or "") / "evals" / "evals.jsonl"
    rows = []
    for row in _jsonl(path):
        if str(row.get("ts") or "")[:10] == day:
            rows.append(row)
    return rows


def _eval_summary(rows: list) -> str:
    by_model: dict[str, list] = {}
    for row in rows:
        model = str(row.get("config") or "?")
        won = bool(row.get("resolved"))
        by_model.setdefault(model, [0, 0])[0 if won else 1] += 1
    return "\n".join(f"{model}: {v[0]} passed, {v[1]} failed"
                     for model, v in sorted(by_model.items()))


def _failure_causes(settings, day: str) -> list:
    """Today's dead-run diagnoses - runner.diagnose_run over the day's
    runs.jsonl records (never a model call)."""
    try:
        from directive_queue_mcp import runner
        runs = runner.last_runs()
    except Exception:                                   # noqa: BLE001
        return []
    out = []
    for (_repo, _file), rec in runs.items():
        if str(rec.get("started") or "")[:10] != day:
            continue
        try:
            cause = runner.diagnose_run(rec.get("repo"), rec.get("file"),
                                        rec.get("log"))
        except Exception:                               # noqa: BLE001
            cause = None
        if cause:
            out.append(f"{rec.get('repo')}/{rec.get('file')}: {cause}")
    return out[:10]


def digest_items(settings, now: datetime) -> list:
    """eval-digest's emit, once a day: one summarize item over the day's eval
    trials and dispatch failure causes. The served key carries the date, so
    the fill's own dedup makes it once-a-day; empty inputs skip the ask."""
    day = now.date().isoformat()
    trials = _eval_rows_today(settings, day)
    causes = _failure_causes(settings, day)
    if not trials and not causes:
        return []
    return [{"key": f"digest:{day}", "kind": "summarize",
             "workload": "eval-digest", "id": f"eval-digest:{day}",
             "prompt": DIGEST_PROMPT.format(
                 evals=_eval_summary(trials) or "none",
                 causes="\n".join(causes) or "none")}]


def _latest_note(settings, marker: str) -> str:
    """The newest served note whose filename carries `marker`, body only -
    the eval-digest's fold-into-mail source."""
    folder = Path(getattr(settings, "state_dir", "") or "") / "free" / "served"
    try:
        names = sorted(p for p in folder.glob(f"*{marker}*.md"))
    except (OSError, TypeError):
        return ""
    if not names:
        return ""
    try:
        text = names[-1].read_text(encoding="utf-8")
    except OSError:
        return ""
    return text.split("\n\n", 1)[1].strip() if "\n\n" in text else text.strip()


def digest_append(settings, body: str) -> str:
    """eval-digest's gated fold: the day's digest rides inside the report mail
    clearly labelled - it never drives a followup or a status. Advisory (and
    autonomous, for a manual-label workload the cap makes unreachable) returns
    the body unchanged."""
    from agentflow_loop import free_ramp
    if free_ramp.stage_for(settings, "eval-digest") == "advisory":
        return body
    digest = _latest_note(settings, "digest-")
    if not digest:
        return body
    stage = free_ramp.stage_for(settings, "eval-digest")
    return f"{body}\n\n--- eval digest (free lane, stage {stage}) ---\n\n{digest}"


# ---- mail-draft -----------------------------------------------------------------


def _default_ask(settings):
    lane = getattr(settings, "free", None) or {}
    if not lane.get("providers"):
        return None

    def ask(kind, prompt, item):
        from agentflow_free import client
        from agentflow_loop import doctor
        try:
            return client.ask(lane, prompt, kind=kind, settings=settings,
                              read_secret=doctor.read_secret,
                              repo=(item or {}).get("repo"))
        except Exception:                               # noqa: BLE001
            return False, "", {}
    return ask


def mail_draft(settings, body: str, *, now: datetime | None = None, ask=None,
               embed=None):
    """mail-draft's emit: one free `draft` first pass over an outbound body at
    least [free.ramp] mail_min_lines long. Records the prediction + served
    note and returns {"id", "draft", "stage", "model"} - None for a short
    body, a dead lane or a failed ask. When [free] fewshot is on and the
    pool is over its floor the prompt leads with the retrieved cases; the
    verdict row records how many rode it (fewshot) and the redacted head
    they were retrieved by (input_head). `embed` is the injection seam
    attach() needs in tests."""
    from agentflow_loop import free_ramp
    now = now or datetime.now()
    lines = [ln for ln in str(body or "").splitlines() if ln.strip()]
    try:
        minimum = int(free_ramp.ramp_cfg(settings).get("mail_min_lines") or 20)
    except (TypeError, ValueError):
        minimum = 20
    if len(lines) < minimum:
        return None
    ask = ask or _default_ask(settings)
    if ask is None:
        return None
    day = now.date().isoformat()
    ident = (f"mail-draft:{day}:"
             f"{hashlib.sha256(str(body).encode('utf-8')).hexdigest()[:12]}")
    base_prompt = MAIL_PROMPT.format(body=body)
    prompt, fewshot_k = free_fewshot.attach(
        settings, {"workload": "mail-draft", "id": ident}, base_prompt,
        embed=embed)
    try:
        ok, text, meta = ask("draft", prompt, {})
    except Exception:                                   # noqa: BLE001
        return None
    if not ok or not str(text or "").strip():
        return None
    draft = str(text)
    stage = free_ramp.stage_for(settings, "mail-draft")
    _write_note(settings, now, "mail-draft", ident, draft, meta, stage)
    try:
        outcomes.record_prediction(
            _outcomes_path(settings), workload="mail-draft", id=ident,
            prediction=_claim("mail-draft", draft),
            model=(meta or {}).get("model"),
            provider=(meta or {}).get("provider"), at=now,
            fewshot=fewshot_k,
            input_head=(free_fewshot.input_head(
                base_prompt,
                secrets_file=getattr(settings, "secrets_file", None))
                if free_fewshot.enabled(settings) else None))
    except Exception:                                   # noqa: BLE001
        pass
    return {"id": ident, "draft": draft, "stage": stage,
            "model": (meta or {}).get("model")}


def mail_send(settings, body: str, send_fn, *, now: datetime | None = None,
              ask=None):
    """The mail-draft call-site seam: emit the free draft, run the real send,
    then note_sent's verdict - identical body = correct, high-overlap edit =
    partial, no draft or a failed send leaves the row pending until the
    joiner discards it. At gated+ the draft appends to the outgoing body,
    labelled for the human to send or edit. Returns send_fn's message id."""
    from agentflow_free import outcomes as _oc
    now = now or datetime.now()
    info = mail_draft(settings, body, now=now, ask=ask)
    outgoing = str(body)
    if info and info["stage"] in ("gated", "autonomous"):
        outgoing += (f"\n\n--- free-lane draft (model {info['model'] or '-'}, "
                     f"stage {info['stage']}) - send or edit as you wish ---\n\n"
                     f"{info['draft']}")
    mid = send_fn(outgoing)
    if info is not None:
        try:
            human_signal.mail_outcome(
                getattr(settings, "state_dir", None),
                repo=str(getattr(settings, "name", "") or ""),
                file="mail-draft", actor=_mail_actor(),
                source_id=info["id"],
                sent=str(body) if mid is not None else None,
                drafted=info["draft"])
        except Exception:                               # noqa: BLE001
            pass
    if info is not None and mid is not None:
        try:
            _oc.note_sent(_outcomes_path(settings), workload="mail-draft",
                          id=info["id"], sent=str(body), drafted=info["draft"],
                          at=now)
        except Exception:                               # noqa: BLE001
            pass
    return mid


def _mail_actor() -> str:
    """The human the draft lands for: the install's robert-claude actor, the
    bare name when unconfigured - the same actor every human-side write
    carries, never the model's."""
    try:
        from directive_queue_mcp import config as dq_config
        return dq_config.human_actor("robert-claude")
    except Exception:                                   # noqa: BLE001
        return "robert-claude"
