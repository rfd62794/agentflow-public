"""Cloud cost, part 2: the December backfill CSV and merged-PR counts (docs/CLOUD_COST.md).

The CSV is data only: no cell is ever run or fetched. Merged PRs come from a CSV or `gh api`.
"""

from __future__ import annotations

import csv
import json
import math
import re
import subprocess
from collections import Counter
from datetime import UTC, date, datetime, tzinfo
from pathlib import Path

from agentflow_loop.cloud_cost import (
    CostError,
    _check_out,
    _iso,
    local_day,
    make_record,
    parse_time,
)
from agentflow_loop.cost_per_work import ET

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


# ---- the December backfill CSV ------------------------------------------------------------

_ISO_IN_TEXT = re.compile(r"(\d{4}-\d{2}-\d{2})[ T](\d{1,2}:\d{2})(?::(\d{2}))?\s*"
                          r"(Z|ET\b|[+-]\d{2}:?\d{2})?")
_CLOCK_ET = re.compile(r"~?\s*(\d{1,2}):(\d{2})\s*ET\b")
_MACHINE = re.compile(r"\b([a-z]\d[a-z]?-(?:standard|highcpu|highmem|medium|small|micro)"
                      r"(?:-\d+)?)\b")
# verify ledger outcomes -> record outcomes. moved/conflict: the head moved or did not merge,
# so no suite ran.
_LEDGER_OUTCOME = {"safe": "pass", "not_safe": "fail", "inconclusive": "unknown",
                   "moved": "no_tests", "conflict": "no_tests", "error": "error"}


def _when_in_text(text: str, day: str, tz: tzinfo) -> tuple[datetime | None, bool]:
    """(time, approximate) from a cell such as "2026-12-06 19:41 ET", "~19:25 ET" (on
    `day`) or "... 2026-12-06T01:17Z". A time with no zone is read in `tz`."""
    text = text or ""
    m = _ISO_IN_TEXT.search(text)
    if m:
        d, hm, sec, zone = m.groups()
        base = datetime.fromisoformat(f"{d}T{hm.zfill(5)}:{sec or '00'}")
        if zone in (None, "ET"):
            dt = base.replace(tzinfo=tz)
        elif zone == "Z":
            dt = base.replace(tzinfo=UTC)
        else:
            dt = datetime.fromisoformat(f"{base.isoformat()}{zone[:3]}:{zone[-2:]}")
        return dt.astimezone(UTC), "~" in text[:m.start() + 1]
    m = _CLOCK_ET.search(text)
    if m and day:
        dt = datetime.fromisoformat(f"{day}T{int(m.group(1)):02d}:{m.group(2)}:00")
        return dt.replace(tzinfo=tz).astimezone(UTC), "~" in text
    return None, False


def _int(text) -> int | None:
    try:
        return int(str(text).strip())
    except (TypeError, ValueError):
        return None


def _float(text) -> float | None:
    try:
        n = float(str(text).strip())
    except (TypeError, ValueError):
        return None
    return n if math.isfinite(n) and n >= 0 else None


def _backfill_outcome(row: dict) -> str:
    text = " ".join(str(row.get(k) or "") for k in ("run_id", "source"))
    m = re.search(r"\boutcome=([a-z_]+)", text)
    if m:
        return _LEDGER_OUTCOME.get(m.group(1), "unknown")
    passed, failed = _int(row.get("units_passed")), _int(row.get("units_failed"))
    if failed:
        return "fail"
    if failed == 0 and passed:
        return "pass"
    if failed == 0 and passed == 0:
        return "no_tests"
    if re.search(r"\b(RED|FAIL(ED)?)\b", text):
        return "fail"
    if re.search(r"\b(GREEN|OK)\b", text):
        return "pass"
    return "unknown"


def _backfill_repo(row: dict, hints: list[str]) -> str:
    text = " ".join(str(row.get(k) or "") for k in ("run_id", "sha", "source", "machine"))
    m = re.search(r"\brepo=([A-Za-z0-9_.-]+)", text)
    if m:
        return m.group(1)
    m = re.search(r"github\.com/[A-Za-z0-9_.-]+/([A-Za-z0-9_.-]+)/pull/", text)
    if m:
        return m.group(1)
    for name in hints:
        if re.search(rf"\b{re.escape(name)}\b", text):
            return name
    return ""


def _backfill_project(machine: str) -> str:
    m = re.search(r"\bproject ([a-z][a-z0-9-]{4,})", machine or "")
    if m:
        return m.group(1)
    m = re.search(r"Cloud Build, ([a-z][a-z0-9-]{4,})", machine or "")
    return m.group(1) if m else ""


def import_backfill(rows: list[dict], prices: dict, *, vm_provisioning: str = "on_demand",
                    vm_on_since: datetime | None = None, repo_hints: list[str] | None = None,
                    cost_basis: str = "unknown", tz: tzinfo = ET
                    ) -> tuple[list[dict], list[str], list[str]]:
    """(records, skipped lines, warnings) from the backfill CSV's rows (as csv.DictReader
    gives them: date_et, run_id, pr, sha, builds, machine, start, finish, billed_min,
    units_passed, units_failed, usd_est, kind, who, source). The CSV is data only: no cell
    is ever run or fetched. A row with builds = 0 (an attempt that never started a build)
    is skipped and listed."""
    hints = list(repo_hints or [])
    records, skipped, warnings = [], [], []
    seen: Counter = Counter()
    for n, row in enumerate(rows, start=2):           # line 1 is the header
        rid = str(row.get("run_id") or "").strip()
        machine = str(row.get("machine") or "")
        if str(row.get("builds") or "").strip() == "0":
            skipped.append(f"line {n} {rid[:50]!r}: no build ran (builds=0)")
            continue
        if re.search(r"cloud build", machine, re.IGNORECASE):
            source = "cloud_build"
        elif re.search(r"\b(VM|GCE|Compute Engine)\b", machine):
            source = "vm"
        else:
            skipped.append(f"line {n} {rid[:50]!r}: cannot tell a VM from a Cloud Build run")
            continue
        day = str(row.get("date_et") or "").strip()
        start, approx_s = _when_in_text(str(row.get("start") or ""), day, tz)
        finish, approx_f = _when_in_text(str(row.get("finish") or ""), day, tz)
        if start and finish and finish < start:
            finish = None
        listed = _float(row.get("billed_min"))
        wall = billed = None
        if source == "vm":
            wall = listed                              # the CSV's VM minutes are wall minutes
            if wall is None and start and finish:
                wall = round((finish - start).total_seconds() / 60, 1)
            if wall is None:
                m = re.search(r"\b(?:secs=(\d+)|(\d+) s\b)", str(row.get("source") or ""))
                if m:
                    wall = round(int(m.group(1) or m.group(2)) / 60, 1)
        else:
            billed = listed
        sha = str(row.get("sha") or "").strip()
        notes = []
        if approx_s or approx_f:
            notes.append("approximate times")
        if not (start or finish):
            notes.append("no times; day from date_et")
        seen[rid] += 1
        run_id = rid if seen[rid] == 1 else f"{rid}#{seen[rid]}"
        mtype = _MACHINE.search(machine)
        who = re.split(r" \(|,", str(row.get("who") or ""))[0].strip()[:60]
        try:
            rec = make_record(
                run_id=run_id, source=source, repo=_backfill_repo(row, hints),
                project=_backfill_project(machine), pr=_int(row.get("pr")),
                commit=sha if re.fullmatch(r"[0-9a-f]{7,40}", sha) else None,
                started=start, finished=finish, day=day or None,
                machine_type=mtype.group(1) if mtype else None,
                provisioning=vm_provisioning if source == "vm" else None,
                billed_minutes=billed, wall_minutes=wall,
                outcome=_backfill_outcome(row), tests_passed=_int(row.get("units_passed")),
                tests_failed=_int(row.get("units_failed")), prices=prices,
                usd_est=_float(row.get("usd_est")), agent=who, note="; ".join(notes),
                evidence=str(row.get("source") or "")[:300], cost_basis=cost_basis, tz=tz)
        except (CostError, ValueError) as exc:
            skipped.append(f"line {n} {rid[:50]!r}: {exc}")
            continue
        when = parse_time(rec["started_at"]) or parse_time(rec["finished_at"])
        if source == "vm" and vm_on_since and when and when < vm_on_since:
            warnings.append(f"{run_id} ran at {_iso(when)}, before --vm-on-since "
                            f"{_iso(vm_on_since)}: the VM was on earlier than assumed")
        records.append(rec)
    return records, skipped, warnings


# ---- merged PRs ---------------------------------------------------------------------------

def merged_from_csv(path: Path, tz: tzinfo = ET) -> list[dict]:
    """Merged PRs from a CSV with `merged_at` (ISO; no zone = UTC) or `day` (local date),
    and optional `repo`, `pr`. Each row is one merged PR."""
    out = []
    with Path(path).expanduser().open(encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh):
            at = parse_time(row.get("merged_at"))
            day = local_day(at, tz) if at else str(row.get("day") or "").strip()
            try:
                date.fromisoformat(day)
            except ValueError:
                continue
            out.append({"repo": row.get("repo") or "", "pr": _int(row.get("pr")),
                        "merged_at": _iso(at), "day": day})
    return out


# Pages of 100 closed PRs read per repo. Reaching it before the window's start is warned.
GH_PAGE_CAP = 10


def gh_merged_prs(repos: list[str], start: datetime, end: datetime, runner=None,
                  warn: list | None = None, tz: tzinfo = ET) -> list[dict]:
    """PRs merged in [start, end) across `repos` (owner/name), read with `gh api`."""
    warn = [] if warn is None else warn
    run = runner or (lambda args: subprocess.run(args, capture_output=True, text=True,
                                                  encoding="utf-8", errors="replace",
                                                  check=False,
                                                  creationflags=_NO_WINDOW).stdout)
    out = []
    for repo in repos:
        for page in range(1, GH_PAGE_CAP + 1):
            url = (f"repos/{repo}/pulls?state=closed&sort=updated&direction=desc"
                   f"&per_page=100&page={page}")
            text = run(["gh", "api", url])
            try:
                prs = json.loads(text) if text else None
            except ValueError:
                prs = None
            if not isinstance(prs, list):
                warn.append(f"could not read PRs of {repo} (gh api); its merges count as 0")
                break
            for pr in prs:
                at = parse_time(pr.get("merged_at"))
                if at and start <= at < end:
                    out.append({"repo": repo.split("/")[-1], "pr": pr.get("number"),
                                "merged_at": _iso(at), "day": local_day(at, tz)})
            oldest = parse_time(prs[-1].get("updated_at")) if prs else None
            if not prs or (oldest is not None and oldest < start):
                break
            if page == GH_PAGE_CAP:
                warn.append(f"{repo}: stopped at the page cap ({GH_PAGE_CAP} pages of 100 "
                            "closed PRs) before reaching the start of the window; older "
                            "merges are not counted")
    return out


def write_merged_csv(path: Path, merged: list[dict]) -> None:
    path = _check_out(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["repo", "pr", "merged_at", "day"])
        w.writeheader()
        w.writerows(merged)
