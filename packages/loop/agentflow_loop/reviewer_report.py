"""The reviewer_json payload: the reviewer agent's one-object answer, parsed.

defs/agents/reviewer.yaml (output: review_json) answers a diff review with
{"verdict": SAFE|NEEDS_CHANGES, "concerns": [{file, line, severity,
cause_class}]} - reviewer_json is that output's payload shape. parse() is the
contract's loud half: a bad verdict, a bad severity or cause_class, or a
concern without file/line raises ReportError rather than let a malformed
verdict read as a review. Pure - no files, no settings, no provider.
"""

from __future__ import annotations

import json

VERDICTS = ("SAFE", "NEEDS_CHANGES")
SEVERITIES = ("low", "medium", "high")
# The fixed enum from Outcome_Event_Ledger_Directive (PR #928), literals only.
CAUSE_CLASSES = ("harness", "builder", "coordination", "other")


class ReportError(ValueError):
    """A reviewer answer that is not a valid reviewer_json object."""


def _json_object(text: str) -> dict | None:
    """The first decodable JSON object in `text`, or None - cheap models wrap
    the answer in prose or a code fence, so scan rather than demand the whole
    body parse. Same raw_decode walk as agentflow_agents.runner._json_object."""
    start = str(text or "").find("{")
    while start != -1:
        try:
            data, _ = json.JSONDecoder().raw_decode(text, start)
        except (json.JSONDecodeError, ValueError):
            start = text.find("{", start + 1)
            continue
        if isinstance(data, dict):
            return data
        start = text.find("{", start + 1)
    return None


def parse(text: str) -> dict:
    """Validate `text` as reviewer_json and return it normalized (verdict
    upper-cased, severity and cause_class lower-cased, concerns as dicts).
    ReportError on: no JSON object, a verdict outside SAFE|NEEDS_CHANGES, a
    severity outside low|medium|high, a cause_class outside the fixed enum,
    or a concern missing file/line."""
    data = _json_object(text)
    if data is None:
        raise ReportError("reviewer_json produced no JSON object")
    verdict = str(data.get("verdict") or "").strip().upper()
    if verdict not in VERDICTS:
        raise ReportError(
            f"reviewer_json verdict must be SAFE or NEEDS_CHANGES, got {data.get('verdict')!r}")
    concerns = data.get("concerns", [])
    if not isinstance(concerns, list):
        raise ReportError("reviewer_json concerns must be a list")
    out = []
    for concern in concerns:
        if not isinstance(concern, dict):
            raise ReportError(f"reviewer_json concern must be an object, got {concern!r}")
        file, line = concern.get("file"), concern.get("line")
        if not file or line is None:
            raise ReportError("reviewer_json concern requires file and line")
        severity = str(concern.get("severity") or "").strip().lower()
        if severity not in SEVERITIES:
            raise ReportError(
                f"reviewer_json severity must be one of {list(SEVERITIES)}, "
                f"got {concern.get('severity')!r}")
        cause = str(concern.get("cause_class") or "").strip().lower()
        if cause not in CAUSE_CLASSES:
            raise ReportError(
                f"reviewer_json cause_class must be one of {list(CAUSE_CLASSES)}, "
                f"got {concern.get('cause_class')!r}")
        out.append({"file": str(file), "line": line,
                    "severity": severity, "cause_class": cause})
    return {"verdict": verdict, "concerns": out}
