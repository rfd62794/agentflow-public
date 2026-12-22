"""Devin tracking: live quota, per-session tokens, and context fill, evaluated together.

Sources (verified live 2026-09-25, docs/notes/2026-09-25-devin-usage-detection-research.md):

- ``GET  https://app.devin.ai/api/{org}/billing/quota/usage`` — daily/weekly
  quota percent used, reset times, overage balance in dollars. The headless
  form of the in-app usage meter.
- ``POST https://server.codeium.com/exa.seat_management_pb.SeatManagementService/GetUserStatus``
  — the richer Connect-RPC variant: remaining-percent fields, plan window,
  orgId, billing strategy. Auth is the local session token inside the request
  body's ``metadata.apiKey``, not a header.
- ``%APPDATA%\\devin\\cli\\sessions.db`` (read-only) — ``sessions.metadata``
  ``response_dimensions`` is the per-session token rollup ``/session-stats``
  prints; ``message_nodes.metadata.num_tokens_preceding`` is the context
  window's fill at each turn.

Both endpoints are undocumented; every reader degrades to
``{"available": False, "error": ...}`` and the local DB is the fallback.
The credential is read at call time and never logged, stored, or returned.
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import tomllib
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

from .devin_sessions import _execute_bounded

API_SERVER = "https://server.codeium.com"
WEBAPP = "https://app.devin.ai"
USER_STATUS = ("/exa.seat_management_pb.SeatManagementService"
               "/GetUserStatus")
CONNECT_HEADERS = {"Content-Type": "application/json",
                   "Connect-Protocol-Version": "1"}
HTTP_TIMEOUT = 15
# A session whose context fill reaches this share of the model's window is
# flagged: compaction and degraded answers live past it.
CONTEXT_WARN = 0.85
# devin-usage.jsonl heartbeat: snapshots append on any quota/token change, or
# unconditionally this often so a flat day still proves the tracker ran.
SNAPSHOT_HEARTBEAT = timedelta(hours=1)
# The unattended loop re-collects quota + credits this often so the spend
# gates' newest snapshot stays inside the 30-minute freshness window
# (snapshots.FRESH_AFTER) the gates require before they trust it.
POLL_AFTER = timedelta(minutes=15)
MAX_SNAPSHOT_LINES = 5000


def default_credentials() -> Path | None:
    """The CLI's credentials.toml under %APPDATA% (None when unset/missing)."""
    appdata = os.environ.get("APPDATA")
    if not appdata:
        return None
    path = Path(appdata) / "devin" / "credentials.toml"
    return path if path.is_file() else None


def default_sessions_db() -> Path | None:
    """%APPDATA%/devin/cli/sessions.db (None when %APPDATA% is unset)."""
    appdata = os.environ.get("APPDATA")
    return Path(appdata) / "devin" / "cli" / "sessions.db" if appdata else None


def load_credentials(path=None) -> dict | None:
    """{api_key, api_server, webapp_host} from credentials.toml; None on any
    gap. The api_key is a session token: callers pass it to the wire helpers
    and never surface it."""
    try:
        path = Path(path) if path else default_credentials()
        if path is None:
            return None
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return None
    key = data.get("windsurf_api_key")
    if not isinstance(key, str) or not key:
        return None
    host = str(data.get("devin_webapp_host") or "app.devin.ai")
    host = host.removeprefix("https://").removeprefix("http://").rstrip("/")
    return {"api_key": key,
            "api_server": str(data.get("api_server_url") or API_SERVER).rstrip("/"),
            "webapp_host": f"https://{host}"}


def _request(url: str, *, opener, body: dict | None = None,
             headers: dict | None = None, scrub: str | None = None):
    """One JSON request through the injected opener; returns (parsed, None)
    or (None, "reason"). The opener seam keeps tests off the network. A
    server that echoes the request in an error page would leak the session
    token into the error string, so `scrub` replaces it before returning."""
    try:
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode() if body is not None else None,
            method="POST" if body is not None else "GET",
            headers=headers or {})
        with contextlib.closing(opener(req, timeout=HTTP_TIMEOUT)) as resp:
            return json.loads(resp.read()), None
    except Exception as exc:                                 # noqa: BLE001
        detail = ""
        try:
            detail = exc.read()[:200].decode("utf-8", errors="replace")  # type: ignore[union-attr]
        except Exception:                                    # noqa: BLE001
            pass
        err = f"{exc}" + (f" ({detail})" if detail else "")
        if scrub:
            err = err.replace(scrub, "***")
        return None, err


def _num(value) -> float | None:
    """JSON int64s may arrive as strings (overageBalanceMicros does); coerce."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _json(raw) -> dict | None:
    """sessions.metadata as a dict; None on any gap or non-object shape."""
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _iso_from_unix(value) -> str | None:
    try:
        return datetime.fromtimestamp(int(value)).astimezone().isoformat()
    except (TypeError, ValueError, OSError):
        return None


def user_status(creds: dict, *, opener=None, ide_version: str = "1.0.0") -> dict:
    """GetUserStatus -> normalized quota/plan fields. Org id and plan window
    are here even when the narrower quota endpoint answers nothing. The
    server requires a semver-shaped ideVersion (any semver; verified
    2026-09-25: "cli" gets a 500, "1.0.0" answers)."""
    opener = opener or urllib.request.urlopen
    body = {"metadata": {"apiKey": creds["api_key"], "ideName": "devin",
                         "ideVersion": ide_version, "extensionName": "devin",
                         "extensionVersion": ide_version, "locale": "en"}}
    data, err = _request(creds["api_server"] + USER_STATUS, opener=opener,
                         body=body, headers=CONNECT_HEADERS,
                         scrub=creds["api_key"])
    if err:
        return {"available": False, "error": err}
    if not isinstance(data, dict):
        return {"available": False, "error": "not a JSON object"}
    try:
        status = data.get("userStatus") or {}
        plan = status.get("planStatus") or {}
        info = plan.get("planInfo") or {}
        devin = info.get("devinInfo") or {}
        micros = _num(plan.get("overageBalanceMicros"))
        return {
            "available": True,
            "org_id": devin.get("orgId"),
            "plan_name": info.get("planName"),
            "tier": status.get("teamsTier") or info.get("teamsTier"),
            "billing_strategy": info.get("billingStrategy"),
            "daily_remaining_pct": _num(plan.get("dailyQuotaRemainingPercent")),
            "weekly_remaining_pct": _num(plan.get("weeklyQuotaRemainingPercent")),
            "overage_usd": micros / 1e6 if micros is not None else None,
            "daily_reset_at": _iso_from_unix(plan.get("dailyQuotaResetAtUnix")),
            "weekly_reset_at": _iso_from_unix(plan.get("weeklyQuotaResetAtUnix")),
            "plan_start": plan.get("planStart"),
            "plan_end": plan.get("planEnd"),
            "hide_daily_quota": bool(info.get("hideDailyQuota")),
            "usage_action": ((devin.get("requestUsageAction") or {})
                             .get("label")),
        }
    except (AttributeError, TypeError) as exc:
        return {"available": False, "error": f"unparsed: {exc}"}


def quota_usage(webapp_host: str, org_id: str, api_key: str, *,
                opener=None) -> dict:
    """/api/{org}/billing/quota/usage -> percent USED (0 = fresh), reset ISOs,
    overage in dollars."""
    opener = opener or urllib.request.urlopen
    url = f"{webapp_host}/api/{org_id}/billing/quota/usage"
    data, err = _request(url, opener=opener,
                         headers={"Authorization": f"Bearer {api_key}",
                                  "Accept": "application/json"},
                         scrub=api_key)
    if err:
        return {"available": False, "error": err}
    if not isinstance(data, dict):
        return {"available": False, "error": "not a JSON object"}
    return {
        "available": True,
        "daily_pct": data.get("daily_percentage"),
        "weekly_pct": data.get("weekly_percentage"),
        "daily_reset_at": data.get("daily_reset_at"),
        "weekly_reset_at": data.get("weekly_reset_at"),
        "overage_usd": data.get("overage_balance"),
        "hide_daily_quota": bool(data.get("hide_daily_quota")),
        "is_quota_plan": bool(data.get("is_quota_plan")),
    }


def collect_quota(creds: dict | None, org_id: str | None = None, *,
                  opener=None) -> dict:
    """The account's live quota picture: quota_usage when an org id is known
    (config or GetUserStatus), user_status always as the wider read. Never
    raises."""
    if not creds:
        return {"available": False, "error": "no devin credentials"}
    status = user_status(creds, opener=opener)
    org = org_id or (status.get("org_id") if status.get("available") else None)
    quota = (quota_usage(creds["webapp_host"], org, creds["api_key"],
                         opener=opener)
             if org else {"available": False, "error": "no org id"})
    if quota.get("available"):
        out = {**quota, "source": "quota_usage"}
    elif status.get("available"):
        out = {"available": True, "source": "user_status",
               "daily_pct": (None if status["daily_remaining_pct"] is None
                             else 100.0 - status["daily_remaining_pct"]),
               "weekly_pct": (None if status["weekly_remaining_pct"] is None
                              else 100.0 - status["weekly_remaining_pct"]),
               "daily_reset_at": status.get("daily_reset_at"),
               "weekly_reset_at": status.get("weekly_reset_at"),
               "overage_usd": status.get("overage_usd"),
               "hide_daily_quota": status.get("hide_daily_quota")}
    else:
        return {"available": False,
                "error": f"quota: {quota.get('error')}; status: {status.get('error')}"}
    for key in ("org_id", "plan_name", "tier", "billing_strategy",
                "plan_start", "plan_end", "usage_action"):
        if status.get("available") and status.get(key) is not None:
            out.setdefault(key, status[key])
    return out


# --- sessions.db readers ---------------------------------------------------

def _open_ro(db_path) -> sqlite3.Connection | None:
    if db_path is None:
        return None
    try:
        db_path = Path(db_path)
        if not db_path.is_file():
            return None
        # as_uri() percent-encodes; a bare "file:{path}" breaks on ?/#/%.
        return sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro",
                               uri=True)
    except (TypeError, ValueError, OSError, sqlite3.Error):
        return None


def _is_dispatched(working_directory: str) -> bool:
    wd = (working_directory or "").replace("/", "\\").lower()
    return "\\.worktrees\\" in wd


def _rollup_metrics(metadata: str | None) -> dict | None:
    """sessions.metadata.response_dimensions -> token totals, or None when the
    row predates the rollup (fall back to message_nodes then)."""
    if not metadata:
        return None
    try:
        data = json.loads(metadata)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    dims = data.get("response_dimensions")
    if not isinstance(dims, list):
        return None
    out: dict = {}
    for dim in dims:
        if not isinstance(dim, dict):
            continue
        uid = dim.get("uid")
        kind = dim.get("kind")
        if not isinstance(kind, dict):
            continue
        metric = kind.get("CumulativeMetric")
        if uid == "model":
            label = kind.get("Metric")
            if isinstance(label, dict):
                out["model"] = label.get("value")
        elif uid in ("input_tokens", "output_tokens",
                     "cached_input_tokens", "agent_messages"):
            value = isinstance(metric, dict) and metric.get("value")
            out[uid] = float(value) if isinstance(value, (int, float)) else 0.0
    return out or None


def _overlap(a_start: int, a_end: int, since: datetime, now: datetime) -> float:
    """Minutes of [a_start, a_end] (epoch seconds) inside [since, now]."""
    lo, hi = since.timestamp(), now.timestamp()
    return max(0.0, min(a_end, hi) - max(a_start, lo)) / 60.0


def _node_totals(con: sqlite3.Connection, session_id: str,
                 since: datetime) -> dict:
    """Per-turn metrics from message_nodes for sessions with no rollup row:
    input/output/cache tokens of assistant turns since ``since``, each
    request_id counted once."""
    seen: set[str] = set()
    totals = {"input_tokens": 0.0, "output_tokens": 0.0,
              "cache_read_tokens": 0.0, "cache_creation_tokens": 0.0}
    # Every query here runs through devin_sessions' bounded execute: these run
    # on the unattended tick now (devin_meter.snapshot), where an interrupted
    # query is an empty answer, never a stalled loop.
    for (msg,) in _execute_bounded(
            con,
            "SELECT chat_message FROM message_nodes WHERE session_id = ? "
            "AND created_at >= ?", (session_id, int(since.timestamp()))):
        try:
            obj = json.loads(msg)
        except (ValueError, TypeError):
            continue
        if not isinstance(obj, dict) or obj.get("role") != "assistant":
            continue
        meta = obj.get("metadata")
        if not isinstance(meta, dict):
            meta = {}
        rid = meta.get("request_id")
        if rid is not None and rid in seen:
            continue
        if rid is not None:
            seen.add(rid)
        metrics = meta.get("metrics")
        if not isinstance(metrics, dict):
            metrics = {}
        for key in totals:
            value = metrics.get(key)
            if isinstance(value, (int, float)):
                totals[key] += float(value)
    return totals


def session_rollups(db_path, since: datetime, now: datetime) -> dict:
    """Sessions active in [since, now]: token totals (rollup row, else a
    message_nodes scan), kind, model and overlapped minutes."""
    con = _open_ro(db_path)
    if con is None:
        return {"available": False, "error": "sessions.db not readable"}
    out = {"available": True, "by_kind": {"interactive": _new_bucket(),
                                        "dispatched": _new_bucket()},
           "by_model": {}, "sessions": []}
    try:
        rows = _execute_bounded(
            con,
            "SELECT id, working_directory, model, created_at, "
            "last_activity_at, metadata FROM sessions WHERE last_activity_at >= ?",
            (int(since.timestamp()),))
    except sqlite3.Error as exc:
        con.close()
        return {"available": False, "error": str(exc)}
    for sid, wd, model, created, active, meta in rows:
        kind = "dispatched" if _is_dispatched(wd or "") else "interactive"
        # response_dimensions is a lifetime rollup: valid inside the window
        # only when the session itself started inside it. Older sessions that
        # were merely active get the per-node scan, which is windowed.
        roll = _rollup_metrics(meta) if (created or 0) >= since.timestamp() \
            else None
        costs = _json(meta) or {}
        if roll:
            tokens = {"input_tokens": roll.get("input_tokens", 0.0),
                      "output_tokens": roll.get("output_tokens", 0.0),
                      "cache_read_tokens": roll.get("cached_input_tokens", 0.0)}
        else:
            try:
                tokens = _node_totals(con, sid, since)
            except sqlite3.Error:
                # Skip that session's fallback totals when the query fails
                tokens = {"input_tokens": 0.0, "output_tokens": 0.0,
                          "cache_read_tokens": 0.0, "cache_creation_tokens": 0.0}
        sess = {"id": sid, "kind": kind,
                # model id ("swe-2-high") keys by_model; the rollup's display
                # label ("SWE-2 High") is only a fallback, never a second key.
                "model": model or (roll or {}).get("model") or "",
                "minutes": _overlap(created or 0, active or 0, since, now),
                # The ledger's per-session spend (lifetime meter readings, as
                # /session-stats prints); not windowed - created_at says when
                # the session's spend started.
                "credits": _num(costs.get("total_credit_cost")) or 0.0,
                "acu": _num(costs.get("total_acu_cost")) or 0.0,
                "created_at": created,
                **{k: round(v, 1) for k, v in tokens.items()}}
        out["sessions"].append(sess)
        for bucket in (out["by_kind"][kind],
                       out["by_model"].setdefault(sess["model"] or "unknown",
                                                  _new_bucket())):
            bucket["sessions"] += 1
            bucket["minutes"] += sess["minutes"]
            for key in tokens:
                bucket[key] += tokens[key]
    con.close()
    return out


def _new_bucket() -> dict:
    return {"sessions": 0, "minutes": 0.0, "input_tokens": 0.0,
            "output_tokens": 0.0, "cache_read_tokens": 0.0,
            "cache_creation_tokens": 0.0}


def context_fill(db_path, *, limit: int = 50) -> dict:
    """Each session's newest num_tokens_preceding = its context window fill at
    the last recorded turn. Callers divide by the model's context_tokens."""
    con = _open_ro(db_path)
    if con is None:
        return {"available": False, "sessions": []}
    try:
        # The fill at the session's newest node - not MAX(): a compacted
        # session's context drops, and a stale peak would warn forever.
        rows = _execute_bounded(
            con,
            "SELECT m.session_id, s.model, json_extract(m.metadata, "
            "'$.num_tokens_preceding'), s.last_activity_at "
            "FROM message_nodes m JOIN sessions s ON s.id = m.session_id "
            "JOIN (SELECT session_id, MAX(row_id) AS latest FROM message_nodes "
            "      WHERE metadata IS NOT NULL GROUP BY session_id) newest "
            "  ON newest.session_id = m.session_id AND newest.latest = m.row_id "
            "ORDER BY s.last_activity_at DESC LIMIT ?", (limit,))
    except sqlite3.Error:
        con.close()
        return {"available": False, "sessions": []}
    con.close()
    out = []
    for sid, model, fil, active in rows:
        out.append({"id": sid, "model": model or "",
                    "context_tokens": int(fil)
                    if isinstance(fil, (int, float)) else 0,
                    "last_activity_at": active})
    return {"available": True, "sessions": out}


def credit_totals(db_path, now: datetime) -> dict:
    """The credit/ACU meter from sessions.metadata's total_credit_cost /
    total_acu_cost (the same rollup /session-stats prints), bucketed by the
    session's start day - the attribution runs.jsonl uses for dispatched
    minutes: a session straddling midnight charges its whole cost to the day
    it started. `total` is the cumulative meter across every session row;
    diffing two snapshots' credits_total is the honest "spend between them"
    figure (and what the calibration step reads). A missing or unreadable
    db -> {"available": False}."""
    con = _open_ro(db_path)
    if con is None:
        return {"available": False, "error": "sessions.db not readable"}
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    monday = midnight - timedelta(days=now.weekday())
    day_ts, week_ts = midnight.timestamp(), monday.timestamp()
    out = {"available": True, "sessions": 0,
           "credits_today": 0.0, "acu_today": 0.0,
           "credits_week": 0.0, "acu_week": 0.0,
           "credits_total": 0.0, "acu_total": 0.0}
    try:
        rows = _execute_bounded(
            con, "SELECT created_at, metadata FROM sessions", ())
    except sqlite3.Error as exc:
        con.close()
        return {"available": False, "error": str(exc)}
    con.close()
    for created, meta in rows:
        costs = _json(meta) or {}
        credits = _num(costs.get("total_credit_cost")) or 0.0
        acu = _num(costs.get("total_acu_cost")) or 0.0
        out["sessions"] += 1
        out["credits_total"] += credits
        out["acu_total"] += acu
        if isinstance(created, (int, float)):
            if created >= day_ts:
                out["credits_today"] += credits
                out["acu_today"] += acu
            if created >= week_ts:
                out["credits_week"] += credits
                out["acu_week"] += acu
    for key in out:
        if key.startswith(("credits_", "acu_")):
            out[key] = round(out[key], 4)
    return out


# --- snapshot log + evaluation ----------------------------------------------

_SNAPSHOT_KEYS = ("daily_pct", "weekly_pct", "overage_usd",
                  "input_tokens", "output_tokens",
                  "credits_today", "credits_week", "credits_total")


def record(path, snapshot: dict, now: datetime,
           heartbeat: timedelta = SNAPSHOT_HEARTBEAT) -> bool:
    """Append one line to devin-usage.jsonl when the tracked numbers changed
    (or the heartbeat elapsed). Never raises; returns True when written."""
    try:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        last = None
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
            if lines:
                last = json.loads(lines[-1])
        except (OSError, ValueError):
            last = None
        changed = (last is None
                   or any(last.get(k) != snapshot.get(k)
                          for k in _SNAPSHOT_KEYS))
        try:
            age = now - datetime.fromisoformat(str(last["ts"])) \
                if last and last.get("ts") else None
        except (TypeError, ValueError):
            age = None
        if not changed and age is not None and age < heartbeat:
            return False
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": now.isoformat(), **snapshot}) + "\n")
        _trim(path)
        return True
    except Exception:                                        # noqa: BLE001
        return False


def _trim(path) -> None:
    """Cap devin-usage.jsonl at MAX_SNAPSHOT_LINES (newest kept)."""
    try:
        path = Path(path)
        lines = path.read_text(encoding="utf-8").splitlines()
        if len(lines) > MAX_SNAPSHOT_LINES:
            tmp = path.with_suffix(path.suffix + ".tmp")
            tmp.write_text("\n".join(lines[-MAX_SNAPSHOT_LINES:]) + "\n",
                           encoding="utf-8")
            os.replace(tmp, path)
    except OSError:
        pass


def _read_snapshots(path) -> list[dict]:
    try:
        return [json.loads(l) for l in
                Path(path).read_text(encoding="utf-8").splitlines() if l.strip()]
    except (OSError, ValueError):
        return []


def evaluate(db_path, quota: dict, catalog=None, snap_path=None,
             now: datetime | None = None, reserve: float = 0.8,
             heartbeat: timedelta = SNAPSHOT_HEARTBEAT) -> dict:
    """One verdict over all four signals. ``reserve`` is Robert's S1: the
    fraction of either quota unattended work may consume (0.8 = pause at 80%).
    ``catalog`` is an agentflow_models Catalog (context windows per model).
    ``heartbeat`` is record()'s unchanged-data rewrite cadence - the loop's
    poll passes POLL_AFTER so a flat-but-fresh read still re-stamps the file
    inside the gates' 30-minute freshness window."""
    now = now or datetime.now().astimezone()
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    led = session_rollups(db_path, midnight, now)
    fills = context_fill(db_path)
    credits = credit_totals(db_path, now)
    warnings: list[str] = []

    q = {"available": bool(quota.get("available")),
         "source": quota.get("source"),
         "org_id": quota.get("org_id"),
         "daily_pct": quota.get("daily_pct"),
         "weekly_pct": quota.get("weekly_pct"),
         "overage_usd": quota.get("overage_usd"),
         "daily_reset_at": quota.get("daily_reset_at"),
         "weekly_reset_at": quota.get("weekly_reset_at"),
         "hide_daily_quota": quota.get("hide_daily_quota"),
         "plan_name": quota.get("plan_name")}
    if not q["available"]:
        warnings.append(f"quota unreadable: {quota.get('error')}")
    else:
        for key, label in (("daily_pct", "daily"), ("weekly_pct", "weekly")):
            pct = q.get(key)
            if key == "daily_pct" and q.get("hide_daily_quota"):
                continue
            if isinstance(pct, (int, float)) and pct >= reserve * 100:
                warnings.append(
                    f"{label} quota at {pct:.0f}% used (reserve {reserve:.0%})")

    # Overage drift vs the previous snapshot: money spent past quota.
    prior = _read_snapshots(snap_path) if snap_path else []
    previous = prior[-1] if prior else None
    drift = None
    if previous and isinstance(q.get("overage_usd"), (int, float)) \
            and isinstance(previous.get("overage_usd"), (int, float)):
        drift = round(previous["overage_usd"] - q["overage_usd"], 4)
        if drift > 0.005:          # balance went more negative = new billing
            warnings.append(f"extra usage billed ${drift:.2f} since last snapshot")

    if not led.get("available"):
        warnings.append(f"sessions.db unreadable: {led.get('error')}")

    context_rows = []
    if fills.get("available"):
        for sess in fills["sessions"]:
            row = dict(sess)
            variant = catalog.variant(sess["model"]) if catalog else None
            window = getattr(variant, "context_tokens", None)
            if window:
                row["window_tokens"] = window
                row["fill"] = round(sess["context_tokens"] / window, 3)
                if row["fill"] >= CONTEXT_WARN:
                    warnings.append(
                        f"session {sess['id']} at {row['fill']:.0%} of "
                        f"{sess['model']} context")
            context_rows.append(row)

    snapshot = {"daily_pct": q.get("daily_pct"),
                "weekly_pct": q.get("weekly_pct"),
                "overage_usd": q.get("overage_usd"),
                # The spend gate reads these straight off the snapshot line:
                # quota windows' own resets (for back_at) and the daily-quota
                # suppression flag a Max-tier account sets.
                "daily_reset_at": q.get("daily_reset_at"),
                "weekly_reset_at": q.get("weekly_reset_at"),
                "hide_daily_quota": q.get("hide_daily_quota"),
                "quota_source": q.get("source") if q.get("available") else None,
                "sessions_today": (led.get("by_kind") or {})
                .get("interactive", {}).get("sessions", 0)
                + (led.get("by_kind") or {}).get("dispatched", {})
                .get("sessions", 0),
                "input_tokens": sum(b.get("input_tokens", 0.0)
                                    for b in (led.get("by_model") or {}).values()),
                "output_tokens": sum(b.get("output_tokens", 0.0)
                                     for b in (led.get("by_model") or {}).values())}
    if credits.get("available"):
        for key in ("credits_today", "credits_week", "credits_total",
                    "acu_today", "acu_week", "acu_total"):
            snapshot[key] = credits.get(key)
    if snap_path is not None:
        snapshot["recorded"] = record(snap_path, snapshot, now,
                                      heartbeat=heartbeat)

    return {"generated_at": now.isoformat(), "quota": q, "credits": credits,
            "tokens": {"by_kind": led.get("by_kind"),
                       "by_model": led.get("by_model"),
                       "db_available": led.get("available", False)},
            "context": context_rows, "drift_overage_usd": drift,
            "warnings": warnings, "ok": not warnings}


def _fmt(n: float) -> str:
    n = float(n or 0)
    for div, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if n >= div:
            return f"{n / div:.1f}{suffix}"
    return f"{n:.0f}"


def render_text(result: dict) -> str:
    """`agentflow budget devin`: the four signals as lines."""
    lines = []
    q = result.get("quota") or {}
    if q.get("available"):
        line = "Devin quota:"
        if not q.get("hide_daily_quota"):
            line += (f" day {_fmt_or_unknown(q.get('daily_pct'))}"
                     f" · week {_fmt_or_unknown(q.get('weekly_pct'))}")
        else:
            line += f" week {_fmt_or_unknown(q.get('weekly_pct'))}"
        if isinstance(q.get("overage_usd"), (int, float)):
            line += f" · overage ${abs(q['overage_usd']):.2f}" \
                if q["overage_usd"] < 0 else f" · overage credit ${q['overage_usd']:.2f}"
        for key, label in (("daily_reset_at", "day resets"),
                           ("weekly_reset_at", "week resets")):
            if q.get(key):
                line += f" · {label} {q[key]}"
        if q.get("plan_name"):
            line += f" [{q['plan_name']}]"
        if q.get("org_id"):
            line += f" (org {q['org_id']})"
        lines.append(line)
    else:
        lines.append("Devin quota: unknown"
                     + (f" ({result.get('warnings', [''])[0]})"
                        if result.get("warnings") else ""))

    cr = result.get("credits") or {}
    if cr.get("available"):
        lines.append(f"  credits: {cr.get('credits_today', 0):g} today / "
                     f"{cr.get('credits_week', 0):g} this week / "
                     f"{cr.get('credits_total', 0):g} lifetime "
                     f"({cr.get('sessions', 0)} sessions)")

    tokens = result.get("tokens") or {}
    if tokens.get("db_available"):
        for kind in ("dispatched", "interactive"):
            b = (tokens.get("by_kind") or {}).get(kind) or {}
            if b.get("sessions"):
                lines.append(
                    f"  {kind}: {b['sessions']} sessions / "
                    f"{b['minutes']:.0f} min, {_fmt(b.get('input_tokens'))} in / "
                    f"{_fmt(b.get('output_tokens'))} out / "
                    f"{_fmt(b.get('cache_read_tokens'))} cached")
        models = tokens.get("by_model") or {}
        if models:
            lines.append("  by model: " + " · ".join(
                f"{m or '?'} {_fmt(b.get('input_tokens'))}in/"
                f"{_fmt(b.get('output_tokens'))}out"
                for m, b in sorted(models.items(),
                                   key=lambda kv: -kv[1].get("input_tokens", 0))))
    hot = [c for c in result.get("context") or [] if c.get("fill")]
    if hot:
        hot.sort(key=lambda c: -c["fill"])
        lines.append("  context: " + " · ".join(
            f"{c['id']} {c['fill']:.0%} ({c['model']})" for c in hot[:5]))
    for w in result.get("warnings") or []:
        lines.append(f"  ! {w}")
    return "\n".join(lines)


def _fmt_or_unknown(pct) -> str:
    return f"{pct:.0f}% used" if isinstance(pct, (int, float)) else "unknown"
