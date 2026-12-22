"""Claude Code OpenTelemetry `api_request` events against the headless ledger (trial).

OSS_Ledger_Cross_Checks_Directive, part 2. Claude Code emits one `claude_code.api_request`
log event per model call, with session, model, tokens and cost. The directive asked
first whether the console exporter writes to stdout (which would break the one-envelope
`--output-format json` contract `headless._envelope` relies on) or stderr.

Finding (Claude Code 2.1.346, 2026-12-13, run against a local stand-in API, so no model
was called): under `claude -p` the `console` value of OTEL_LOGS_EXPORTER /
OTEL_METRICS_EXPORTER is dropped (its debug log reads `getOtlpLogExporters: types=[]`),
so the console exporter writes to neither stream. `otlp` with `http/json` works and
carries the event. So nothing is wired into `headless.child_env`: the trial parses a
recorded OTLP/HTTP JSON sample only, and docs/notes/2026-12-13-ledger-cross-checks-trial.md
proposes a local OTLP-to-JSONL receiver as a follow-up directive.

The doctor row reads `[ledger_check] otel_jsonl` (one OTLP/HTTP JSON request body per
line - what that receiver would write) and compares each session's summed api_request
tokens and cost with the line `ledger.usage_from` wrote for the same run in
`ledger.jsonl`. Empty key: one info row. Report-only: no ledger line changes.
"""

from __future__ import annotations

import json
from pathlib import Path

EVENT = "api_request"
_FIELDS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens")


def _value(v: dict):
    """One OTLP AnyValue as a plain Python value."""
    if not isinstance(v, dict):
        return None
    for key in ("stringValue", "boolValue", "doubleValue"):
        if key in v:
            return v[key]
    if "intValue" in v:
        try:
            return int(v["intValue"])
        except (TypeError, ValueError):
            return None
    return None


def _attrs(items) -> dict:
    return {a.get("key"): _value(a.get("value")) for a in items or [] if isinstance(a, dict)}


def _num(value) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def api_requests(bodies) -> list[dict]:
    """Every `claude_code.api_request` log record in OTLP/HTTP JSON request bodies
    (dicts or JSON strings), flattened: session, model, ts, job, lane, the four token
    counts and cost_usd. Anything unreadable is skipped."""
    out = []
    for body in bodies or []:
        if isinstance(body, str):
            try:
                body = json.loads(body)
            except ValueError:
                continue
        if not isinstance(body, dict):
            continue
        for rl in body.get("resourceLogs") or []:
            resource = _attrs((rl.get("resource") or {}).get("attributes"))
            for sl in rl.get("scopeLogs") or []:
                for rec in sl.get("logRecords") or []:
                    a = {**resource, **_attrs(rec.get("attributes"))}
                    body_name = _value(rec.get("body") or {})
                    if a.get("event.name") != EVENT and body_name != f"claude_code.{EVENT}":
                        continue
                    out.append({
                        "session": str(a.get("session.id") or ""),
                        "model": str(a.get("model") or ""),
                        "ts": str(a.get("event.timestamp") or ""),
                        "job": str(a.get("job") or ""), "lane": str(a.get("lane") or ""),
                        **{f: int(_num(a.get(f))) for f in _FIELDS},
                        "cost_usd": _num(a.get("cost_usd")),
                    })
    return out


def read_bodies(path) -> list[str]:
    try:
        return [ln for ln in Path(path).read_text(encoding="utf-8").splitlines() if ln.strip()]
    except OSError:
        return []


def by_session(records) -> dict[str, dict]:
    """Per session: calls, tokens_in (fresh + cache read + cache write, as usage_from
    folds them), tokens_out, cost_usd."""
    out: dict[str, dict] = {}
    for r in records or []:
        if not r.get("session"):
            continue
        s = out.setdefault(r["session"], {"calls": 0, "tokens_in": 0, "tokens_out": 0,
                                          "cost_usd": 0.0})
        s["calls"] += 1
        s["tokens_in"] += r["input_tokens"] + r["cache_read_tokens"] + r["cache_creation_tokens"]
        s["tokens_out"] += r["output_tokens"]
        s["cost_usd"] += r["cost_usd"]
    return out


def ledger_by_session(entries) -> dict[str, dict]:
    """ledger.jsonl lines (usage_from records) that name a session, summed per session."""
    out: dict[str, dict] = {}
    for e in entries or []:
        if not isinstance(e, dict) or not e.get("session"):
            continue
        s = out.setdefault(str(e["session"]), {"tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0})
        s["tokens_in"] += int(_num(e.get("tokens_in")))
        s["tokens_out"] += int(_num(e.get("tokens_out")))
        s["cost_usd"] += _num(e.get("cost_usd"))
    return out


def pct_diff(ours: float, reference: float) -> float:
    """|ours - reference| as a percent of the reference (the independent count); a zero
    reference with a non-zero figure is 100%, both zero is 0%."""
    if reference == 0:
        return 0.0 if ours == 0 else 100.0
    return abs(ours - reference) / abs(reference) * 100.0


def compare(otel: dict[str, dict], ledger: dict[str, dict],
            tolerance_pct: float) -> dict:
    """{"over": [(session, field, ledger, otel, pct)] past the tolerance, "agree": n
    sessions within it, "missing": [sessions in OTel with no ledger line]}."""
    out = {"over": [], "agree": 0, "missing": []}
    for session in sorted(otel):
        mine = ledger.get(session)
        if mine is None:
            out["missing"].append(session)
            continue
        worst = []
        for field in ("tokens_in", "tokens_out", "cost_usd"):
            pct = pct_diff(mine[field], otel[session][field])
            if pct > tolerance_pct:
                worst.append((session, field, mine[field], otel[session][field], round(pct, 1)))
        if worst:
            out["over"].extend(worst)
        else:
            out["agree"] += 1
    return out


def _short(session: str) -> str:
    return session[:8] if session else "-"


def doctor_rows(cfg: dict, ledger_entries, tolerance_pct: float) -> list[tuple[bool, str]]:
    """The OTel part's doctor rows: info when no capture is configured or it holds no
    api_request event; a warning per session field past the tolerance."""
    path = str(cfg.get("otel_jsonl") or "").strip()
    if not path:
        return [(True, "ledger check: otel: not wired (under `claude -p` Claude Code drops "
                       "the console exporter; set [ledger_check] otel_jsonl to an OTLP "
                       "JSON capture to compare)")]
    records = api_requests(read_bodies(path))
    if not records:
        return [(True, f"ledger check: otel: no api_request events in {Path(path).name}")]
    otel = by_session(records)
    result = compare(otel, ledger_by_session(ledger_entries), tolerance_pct)
    rows = [(True, f"ledger check: otel: {len(otel)} session(s), {result['agree']} agree "
                   f"with ledger.jsonl within {tolerance_pct:g}%, "
                   f"{len(result['missing'])} not in ledger.jsonl")]
    for session, field, mine, theirs, pct in result["over"]:
        fmt = (lambda v: f"${v:.4f}") if field == "cost_usd" else (lambda v: f"{int(v):,}")
        rows.append((False, f"ledger check: otel: session {_short(session)} {field} ledger "
                            f"{fmt(mine)} vs telemetry {fmt(theirs)} ({pct:g}% off)"))
    return rows
