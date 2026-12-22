"""Eval audit: reclassify trials the results table folded into "unresolved",
inventory the task set, and sanity-check the grader itself.

docs/superpowers/specs/2026-10-04-eval-matrix.md sections 0 and 3.4-3.5, and the
Eval_Pinned_Audit directive. The motivating bug (2026-09-29): 23 of 28 aider
trial logs end in a Gemini 402 RESOURCE_EXHAUSTED retry loop, yet every trial
exited 0 in about two minutes and `eval results` counted each as a fair
unresolved - a quota wall was scored as a capability miss. Until the grader
separates infra from capability, no model result is believable.

Three pure functions, no I/O of their own:

- ``classify_trial(row, log_text)`` -> "infra-lost" | "suspect" | "fair":
  infra-lost when the log or the record's own note shows a provider/harness
  failure - 402/429, RESOURCE_EXHAUSTED, quota/billing, token limit, timeout,
  refusal text, or an explicitly reported empty diff; suspect when the trial
  exited 0 in under 3 minutes with f2p 0 and produced no diff (a shape that
  must never be counted a fair attempt); fair otherwise.
- ``pinned_inventory(tasks_dir)`` -> counts by contract (pinned/gap/...) and by
  size (small/medium/large, bucketed on the task's fail_to_pass count).
- ``grader_sanity(results)`` -> a report that is only ok when the
  control-always-pass task resolved on every recorded trial and the
  known-fail-inverted task never resolved.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Iterable, Mapping
from pathlib import Path

CONTROL_TASK = "control-always-pass"
KNOWN_FAIL_TASK = "known-fail-inverted"

#: Infra-lost markers, checked against the trial's note plus its log text.
#: Provider walls first (a quota death is infra, never a capability miss),
#: then harness stops (timeout, refusal), then an explicitly reported empty
#: diff. The patterns are deliberately specific in the same style as
#: eval_run.BILLING_MARKERS - a bare "402" is not enough (aider's repo-scan
#: progress bar prints file counts like "402/734"); the number must arrive in
#: an error/billing context.
_INFRA_MARKERS = tuple(
    (re.compile(p, re.IGNORECASE), reason) for p, reason in (
        (r'"code"\s*:\s*(402|429)\b', "provider-402/429"),
        (r"\b(402|429)\b.{0,60}(payment|billing|credits|quota|rate|too many)",
         "provider-402/429"),
        (r"RESOURCE_EXHAUSTED", "RESOURCE_EXHAUSTED"),
        (r"prepayment credits|credits are depleted|insufficient[_ ]quota|"
         r"exceeded your current quota|payment required|"
         r"billing.{0,40}(error|required|disabled|not enabled)", "billing/quota"),
        (r"\b429\b", "rate-limit-429"),
        (r"(quota.{0,40}(exceeded|depleted|exhausted|limit)|exceed.{0,20}quota)",
         "quota"),
        (r"hit a token limit|token limit.{0,40}(exceeded|reached|hit)",
         "token-limit"),
        # "timed out" needs whitespace between - a bare word match catches
        # `setTimeout(...)` inside an applied diff.
        (r"timed\s+out|\btimeout\s+after\b|\bdeadline\b|\btimeouterror\b",
         "timeout"),
        (r"refused:|\bRejected\b|permission denied", "refusal"),
        (r"no diff|nothing to commit|working tree clean|empty diff|"
         r"0 files changed", "empty-diff"),
    )
)

#: Provider-wall reasons. Only aider-style logs carry the provider's own error
#: stream; a Devin trial log is the harness's poll output, so these markers are
#: never scanned in it (a refusal/timeout/empty-diff marker still is).
_PROVIDER_REASONS = frozenset({
    "provider-402/429", "RESOURCE_EXHAUSTED", "billing/quota",
    "rate-limit-429", "quota", "token-limit"})
_NON_PROVIDER_MARKERS = tuple(
    m for m in _INFRA_MARKERS if m[1] not in _PROVIDER_REASONS)


def _is_devin(row: dict) -> bool:
    return str(row.get("config") or "").lower().startswith("devin")


#: Evidence a trial produced a diff at all. A log carrying none of these is
#: "no diff" for the suspect check - which is what keeps a quota-stalled or
#: file-begging aider run out of the fair column.
_DIFF_MARKERS = tuple(
    (re.compile(p, re.IGNORECASE | re.MULTILINE), reason) for p, reason in (
        (r"applied edit", "edit-applied"),
        (r"diff --git", "diff"),
        (r"^commit\s+[0-9a-f]{6,}", "commit"),
        (r"\d+ files? changed", "files-changed"),
        (r"create mode", "create-mode"),
        (r"insertions?\(\+\)", "insertions"),
    )
)

#: A trial this fast or faster with f2p 0 and no diff is "suspect", never
#: "unresolved" (eval-matrix spec section 3.5).
SUSPECT_MINUTES = 3.0

#: fail_to_pass-count buckets for the size column of pinned_inventory. The
#: eval-matrix spec ties "small" to f2p <= 2; the rest is a mechanical split.
_SIZE_BUCKETS = ((2, "small"), (15, "medium"))


def _scan(text: str, markers) -> str | None:
    for pattern, reason in markers:
        if pattern.search(text):
            return reason
    return None


def infra_reason(row: dict, log_text: str | None) -> str | None:
    """The infra marker family a trial trips, or None. Checks the record's
    refused count, its exit code, then marker text over note + log."""
    if int(row.get("refused") or 0) > 0:
        return "refused"
    if _is_devin(row):
        found = (_scan(str(row.get("note") or ""), _INFRA_MARKERS)
                 or _scan(log_text or "", _NON_PROVIDER_MARKERS))
    else:
        found = _scan(f"{row.get('note') or ''}\n{log_text or ''}",
                      _INFRA_MARKERS)
    if found:
        return found
    exit_code = row.get("exit")
    if exit_code is not None:
        try:
            if int(exit_code) != 0:
                return "died"
        except (TypeError, ValueError):
            pass
    return None


def classify_trial(row: dict, log_text: str | None = "") -> str:
    """"infra-lost" | "suspect" | "fair" for one evals.jsonl-shaped record.

    A resolved trial is fair: the hidden grader proved the run measured the
    model, whatever noise the log carries. Otherwise any infra marker (in the
    note or the log) loses the trial to infra - including the 402/quota retry
    loops the old results table counted as unresolved. A clean-looking trial
    that exited 0 in under SUSPECT_MINUTES with f2p 0 and no diff evidence in
    its log is "suspect": it may be a real fast miss or a stalled run, but it
    is never a fair capability datapoint.
    """
    row = row or {}
    if row.get("resolved"):
        return "fair"
    if infra_reason(row, log_text) is not None:
        return "infra-lost"
    try:
        exit_ok = int(row.get("exit")) == 0
    except (TypeError, ValueError):
        exit_ok = False
    try:
        minutes = float(row.get("minutes"))
    except (TypeError, ValueError):
        minutes = 0.0
    f2p = row.get("f2p") or (0, 0)
    try:
        f2p_passed = int(f2p[0])
    except (TypeError, ValueError, IndexError):
        f2p_passed = 0
    # A Devin trial's diff lives in its cloud session, never in its log, so
    # "no diff evidence in the log" says nothing about it.
    if (exit_ok and not _is_devin(row) and 0 <= minutes < SUSPECT_MINUTES and f2p_passed == 0
            and log_text and not _scan(log_text, _DIFF_MARKERS)):
        return "suspect"
    return "fair"


def _size_bucket(f2p_total: int) -> str:
    for cap, name in _SIZE_BUCKETS:
        if f2p_total <= cap:
            return name
    return "large"


def pinned_inventory(tasks_dir) -> dict:
    """Counts of every task under tasks_dir, by contract and by size.

    Returns {"tasks": n, "by_contract": {...}, "by_size": {...},
    "by_contract_size": {contract: {size: n}}, "detail": [per-task rows]}.
    Unreadable or unannotated tasks count as "unrated"."""
    by_contract: dict[str, int] = {}
    by_size: dict[str, int] = {}
    by_contract_size: dict[str, dict[str, int]] = {}
    detail = []
    for task_toml in sorted(Path(tasks_dir).glob("*/task.toml")):
        task_dir = task_toml.parent
        try:
            task = tomllib.loads(task_toml.read_text(encoding="utf-8"))
            check = tomllib.loads(
                (task_dir / "check.toml").read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            contract, f2p_total = "unrated", 0
            task_id = task_dir.name
        else:
            contract = str(task.get("contract") or "unrated")
            f2p_total = len(check.get("fail_to_pass") or [])
            task_id = str(task.get("id") or task_dir.name)
        size = _size_bucket(f2p_total)
        by_contract[contract] = by_contract.get(contract, 0) + 1
        by_size[size] = by_size.get(size, 0) + 1
        by_contract_size.setdefault(contract, {}).setdefault(size, 0)
        by_contract_size[contract][size] += 1
        detail.append({"id": task_id, "contract": contract, "size": size,
                       "f2p": f2p_total})
    return {"tasks": len(detail), "by_contract": by_contract,
            "by_size": by_size, "by_contract_size": by_contract_size,
            "detail": detail}


def _resolved_by_task(results) -> dict[str, list[bool]]:
    """Normalise `results` into {task: [resolved, ...]}.

    Accepts an iterable of evals.jsonl-shaped records (dicts carrying "task"
    and "resolved") or a mapping of task -> resolved | [resolved, ...]."""
    out: dict[str, list[bool]] = {}
    if isinstance(results, Mapping):
        items = ((str(k), v) for k, v in results.items())
        for task, value in items:
            flags = value if isinstance(value, (list, tuple)) else [value]
            out.setdefault(task, []).extend(bool(v) for v in flags)
        return out
    for rec in results if isinstance(results, Iterable) else ():
        if not isinstance(rec, dict) or not rec.get("task"):
            continue
        out.setdefault(str(rec["task"]), []).append(bool(rec.get("resolved")))
    return out


def grader_sanity(results, *, control: str = CONTROL_TASK,
                  known_fail: str = KNOWN_FAIL_TASK) -> dict:
    """The control-pair check (eval-matrix spec section 3.4): the grader is
    sane only while the always-pass control resolves and the inverted
    known-fail never does. Red when a control trial fails, when a known-fail
    trial resolves, or when either task simply never ran - a sweep without
    its controls proved nothing about the grader."""
    by_task = _resolved_by_task(results)
    reasons = []
    control_flags = by_task.get(control, [])
    fail_flags = by_task.get(known_fail, [])
    if not control_flags:
        reasons.append(f"no {control} trial recorded: the control never ran")
    elif not all(control_flags):
        reasons.append(f"{control} failed {control_flags.count(False)}/"
                       f"{len(control_flags)} trial(s): the harness or grader "
                       "is broken, not the model")
    if not fail_flags:
        reasons.append(f"no {known_fail} trial recorded: the grader's "
                       "false-positive check never ran")
    elif any(fail_flags):
        reasons.append(f"{known_fail} resolved {fail_flags.count(True)}/"
                       f"{len(fail_flags)} trial(s): the grader passes "
                       "impossible work - no result is trustworthy")
    return {"ok": not reasons,
            "control": {"task": control, "trials": len(control_flags),
                        "resolved": control_flags.count(True)},
            "known_fail": {"task": known_fail, "trials": len(fail_flags),
                           "resolved": fail_flags.count(True)},
            "reasons": reasons}
