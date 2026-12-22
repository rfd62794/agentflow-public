"""The builder's final-message report contract (Persona_Upgrade child 1).

A builder ends its final message with ONE JSON object; the last JSON object in
the message is the report:

    {"files_changed": ["path"],
     "commands": [{"cmd": "uv run pytest -q a.py", "exit": 0}],
     "tests": {"command": "uv run pytest -q a.py",
               "passed": 12, "failed": 0, "skipped": 0},
     "deviations": [], "blocked": null,
     "depends_on": {"declared": [], "unmet": []}}

parse() lifts and validates that object; claims_vs_log() checks each claim
against the run log so the verify pass can hand the verifier a mechanical list
instead of asking a model to compare prose to a log.
"""

from __future__ import annotations

import json
import re


class ReportError(ValueError):
    """The final message has no report, or a field is missing or mistyped."""


FIELDS = ("files_changed", "commands", "tests", "deviations",
          "blocked", "depends_on")


def _last_object(text: str) -> tuple[dict, int] | None:
    """(the last decodable JSON object in `text`, its start offset). A
    decoded object's inner braces are skipped (the scan resumes where it
    ends), so a nested object is never mistaken for the report."""
    found, pos = None, text.find("{")
    while pos != -1:
        try:
            data, end = json.JSONDecoder().raw_decode(text, pos)
        except ValueError:
            pos = text.find("{", pos + 1)
            continue
        if isinstance(data, dict):
            found = (data, pos)
            pos = text.find("{", end)
        else:
            pos = text.find("{", pos + 1)
    return found


def parse(text: str) -> dict:
    """The last JSON object in `text` as a validated builder_report."""
    return _report_span(text)[0]


def _report_span(text: str) -> tuple[dict, int]:
    """(the validated builder_report, the offset where its JSON object
    starts) - the offset lets a caller drop the report's own text before
    checking its claims against the log."""
    hit = _last_object(text)
    if hit is None:
        raise ReportError("no builder_report JSON object in the text")
    data, start = hit
    for field in FIELDS:
        if field not in data:
            raise ReportError(f"builder_report is missing {field!r}")
    if not _str_list(data["files_changed"]):
        raise ReportError("builder_report 'files_changed' must be a list of paths")
    if not isinstance(data["commands"], list) or not all(
            isinstance(c, dict) and isinstance(c.get("cmd"), str)
            and isinstance(c.get("exit"), int) and not isinstance(c.get("exit"), bool)
            for c in data["commands"]):
        raise ReportError("builder_report 'commands' must be a list of {cmd, exit} objects")
    tests = data["tests"]
    if not isinstance(tests, dict) or not isinstance(tests.get("command"), str) \
            or not all(isinstance(tests.get(k), int) and not isinstance(tests.get(k), bool)
                       for k in ("passed", "failed", "skipped")):
        raise ReportError("builder_report 'tests' must be {command, passed, failed, skipped}")
    if not isinstance(data["deviations"], list):
        raise ReportError("builder_report 'deviations' must be a list")
    if data["blocked"] is not None and not isinstance(data["blocked"], str):
        raise ReportError("builder_report 'blocked' must be a string or null")
    depends = data["depends_on"]
    if not isinstance(depends, dict) or not _str_list(depends.get("declared")) \
            or not _str_list(depends.get("unmet")):
        raise ReportError("builder_report 'depends_on' must be {declared, unmet} lists")
    return data, start


def _str_list(value) -> bool:
    return isinstance(value, list) and all(isinstance(v, str) for v in value)


def claims_vs_log(report, log: str) -> list[str]:
    """One short issue per report claim the log does not support; [] = clean.

    `report` is the parsed dict or the raw final-message text; a report that
    does not parse yields the single issue "no builder_report found"."""
    if not isinstance(report, dict):
        try:
            report = parse(str(report))
        except ReportError:
            return ["no builder_report found"]
    issues, lines = [], log.splitlines()
    for entry in report["commands"]:
        cmd = entry["cmd"]
        hits = [i for i, line in enumerate(lines) if cmd in line]
        if not hits:
            issues.append(f"command never appears in the log: {cmd}")
        elif entry["exit"] == 0 and any(
                i + 1 < len(lines) and "Traceback" in lines[i + 1] for i in hits):
            issues.append(f"command claims exit 0 but a traceback follows it: {cmd}")
    for path in report["files_changed"]:
        if path not in log:
            issues.append(f"files_changed path appears nowhere in the log: {path}")
    for key in ("passed", "failed", "skipped"):
        n = report["tests"][key]
        # a zero claim is skipped on purpose: pytest only prints a count for
        # a bucket that has tests ("1 failed"), never "0 failed"/"0 skipped",
        # so n=0 has no log line to match against
        if n and not re.search(rf"\b{n} {key}\b", log):
            issues.append(f'tests.{key}={n} has no "{n} {key}" line in the log')
    return issues


def mechanical_prefix(tail: str) -> str:
    """The "Mechanical check:" line the verify pass prepends to a log tail
    holding a parsable builder_report, else "" - a log with no report goes to
    the verifier exactly as it always did."""
    try:
        report, start = _report_span(tail)
    except ReportError:
        return ""
    # claims are checked against the log minus the report's own JSON - the
    # report restates every command and path it claims, so the report span
    # itself must not count as log evidence
    issues = claims_vs_log(report, tail[:start])
    detail = "; ".join(issues) if issues else "no issues"
    return f"Mechanical check: {detail}\n\n"
