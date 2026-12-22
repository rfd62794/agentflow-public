"""Is the default branch red? A pure detector over sha-keyed evidence
(Main_Red_Fast_Lane directive, item 1).

Input: the newest sha-keyed verify record for the default branch - a stored
lane report (`verify_reports.stored_report`, outcome/safe/counts/new_failures)
or an Evidence record (`evidence.read`, suite counts + failures). Output:
`{status, red, sha, failing, since, source}` where status is "red", "green"
or "unknown". Unreadable, absent, stale or unverdict-shaped evidence is
`unknown`, never red: uncertainty never files a fix.

`cfg()` resolves the `[janitor.main_red]` sub-table (a registered `janitor`
section key - never a top-level section): the janitor kind's apply/cooldown/
caps plus `died_retries` (the verify lane's re-run budget for a `died`
outcome) and `stale_after_min` (the evidence-freshness floor).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

RED = "red"
GREEN = "green"
UNKNOWN = "unknown"

DEFAULT_STALE_AFTER_MIN = 180.0
DEFAULT_DIED_RETRIES = 2

_CFG_DEFAULTS = {"apply": False, "cooldown_min": 120, "max_open_fixes": 1,
                 "mail_cooldown_min": 360, "died_retries": DEFAULT_DIED_RETRIES,
                 "stale_after_min": DEFAULT_STALE_AFTER_MIN}


def _sub_table(settings) -> dict:
    """The `[janitor.main_red]` table as a dict; absent section -> {}."""
    raw = getattr(settings, "janitor", None) or {}
    get = raw.get if isinstance(raw, dict) else (lambda k, d=None: getattr(raw, k, d))
    sub = get("main_red", {}) or {}
    return dict(sub) if isinstance(sub, dict) else {}


def cfg(settings) -> dict:
    """[janitor.main_red] resolved: apply/cooldown_min/max_open_fixes/
    mail_cooldown_min/died_retries/stale_after_min, every default applied on
    an absent or unreadable value."""
    sub = _sub_table(settings)

    def num(key, default):
        try:
            v = float(sub.get(key))
            return max(0, int(v)) if float(v).is_integer() else max(0.0, v)
        except (TypeError, ValueError):
            return default

    return {"apply": bool(sub.get("apply", False)),
            "cooldown_min": num("cooldown_min", _CFG_DEFAULTS["cooldown_min"]),
            "max_open_fixes": num("max_open_fixes", _CFG_DEFAULTS["max_open_fixes"]),
            "mail_cooldown_min": num("mail_cooldown_min",
                                     _CFG_DEFAULTS["mail_cooldown_min"]),
            "died_retries": num("died_retries", DEFAULT_DIED_RETRIES),
            "stale_after_min": num("stale_after_min", DEFAULT_STALE_AFTER_MIN)}


def died_retries(settings) -> int:
    """The lane's re-run budget for a `died` head ([janitor.main_red]
    died_retries, default 2)."""
    return int(cfg(settings)["died_retries"])


def _age_s(ts, now) -> float | None:
    """Seconds between now and an iso timestamp; None when undatable. Aware
    and naive compare naive-utc."""
    try:
        then = datetime.fromisoformat(str(ts))
        if then.tzinfo is not None:
            then = then.astimezone(timezone.utc).replace(tzinfo=None)
        ref = now if isinstance(now, datetime) else datetime.now(timezone.utc)
        if ref.tzinfo is not None:
            ref = ref.astimezone(timezone.utc).replace(tzinfo=None)
        return (ref - then).total_seconds()
    except (TypeError, ValueError, AttributeError):
        return None


def _int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _status_of(record: dict) -> tuple[str, str, list]:
    """(source, status, failing) for a record, ignoring freshness."""
    if "outcome" in record:
        outcome = record.get("outcome")
        if outcome == "safe":
            return "verify_report", GREEN, []
        if outcome == "not_safe":
            failing = [str(f) for f in (record.get("new_failures") or [])]
            if not failing:
                failing = [str(r) for r in (record.get("reasons") or [])]
            return "verify_report", RED, failing
        # conflict / died / verify-error / moved / anything else: no verdict
        # on the branch's suite -> unknown.
        return "verify_report", UNKNOWN, []
    if isinstance(record.get("suite"), dict):
        suite = record["suite"]
        if suite.get("verify_error") or suite.get("timed_out"):
            return "evidence", UNKNOWN, []
        fails = _int(suite.get("failed")) + _int(suite.get("error"))
        if fails > 0:
            failing = [str(f) for f in (suite.get("failures") or [])]
            return "evidence", RED, failing or [f"{fails} failure(s)"]
        if _int(suite.get("skipped")) > 0:
            return "evidence", UNKNOWN, []
        return "evidence", GREEN, []
    return "", UNKNOWN, []


def assess(record, *, now=None, stale_after_min: float = DEFAULT_STALE_AFTER_MIN) -> dict:
    """The detector verdict on one sha-keyed record for the default branch.

    `red` is True only when fresh sha-keyed evidence shows the suite failing;
    absent, unreadable, stale or non-verdict evidence reports `unknown` and
    keeps `since`/`sha`/`source` for the report."""
    out = {"status": UNKNOWN, "red": False, "sha": "", "failing": [],
           "since": "", "source": ""}
    if not isinstance(record, dict):
        return out
    ts = str(record.get("checked_at") or record.get("at") or "")
    out["since"] = ts
    out["sha"] = str(record.get("sha") or record.get("head") or "")
    source, status, failing = _status_of(record)
    out["source"] = source
    if not source or not ts:
        return out                               # no verdict shape / undatable
    age = _age_s(ts, now)
    if age is None or age > float(stale_after_min) * 60:
        return out                               # stale or undatable -> unknown
    out.update(status=status, red=(status == RED), failing=failing)
    return out


def _ts_key(record: dict) -> str:
    return str(record.get("checked_at") or record.get("at") or "")


def _newer(a, b):
    """The fresher of two records by its timestamp; undatable loses."""
    if a is None:
        return b
    if b is None:
        return a
    return b if _ts_key(b) >= _ts_key(a) else a


def _read_json(path) -> dict | None:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _from_evidence(ev) -> dict:
    """An Evidence dataclass as a record dict (assess()'s `suite` shape)."""
    return {"sha": getattr(ev, "head", ""), "branch": getattr(ev, "branch", ""),
            "at": getattr(ev, "at", ""), "suite": dict(getattr(ev, "suite", {}) or {})}


def record_for(state_dir, repo: str, branch: str, head_sha=None) -> dict | None:
    """The newest sha-keyed record for `branch` on this install: the stored
    lane report or the Evidence record, whichever is fresher. `head_sha` pins
    the read to the current head; None scans every record the branch has and
    takes the newest."""
    from agentflow_loop import evidence, verify_reports
    state_dir = Path(state_dir)
    best = None
    if head_sha:
        rep = verify_reports.stored_report(state_dir, repo, branch, head_sha)
        if rep is not None:
            best = rep
        ev = evidence.read(repo, head_sha, state_dir)
        if ev is not None:
            best = _newer(best, _from_evidence(ev))
        return best
    report_dir = state_dir / verify_reports.DIR_NAME / str(repo)
    try:
        reports = sorted(report_dir.glob(f"{verify_reports._slug(branch)}@*.json"))
    except OSError:
        reports = []
    for path in reports:
        if path.name.endswith(".intoto.json"):   # verify_intoto's signed statement, not a report
            continue
        best = _newer(best, _read_json(path))
    ev_dir = state_dir / "evidence"
    try:
        records = sorted(ev_dir.glob("*__*.json"))
    except OSError:
        records = []
    for path in records:
        data = _read_json(path)
        if data is not None and str(data.get("repo") or "") == str(repo) \
                and str(data.get("branch") or "") == str(branch):
            best = _newer(best, data)
    return best


def detect(state_dir, repo: str, branch: str, *, head_sha=None, settings=None,
           now=None, stale_after_min=None) -> dict:
    """assess() over record_for(): `branch`'s newest sha-keyed record,
    staleness floor from [janitor.main_red] when settings resolves."""
    if stale_after_min is None:
        stale_after_min = cfg(settings)["stale_after_min"] if settings is not None \
            else DEFAULT_STALE_AFTER_MIN
    return assess(record_for(state_dir, repo, branch, head_sha),
                  now=now, stale_after_min=stale_after_min)
