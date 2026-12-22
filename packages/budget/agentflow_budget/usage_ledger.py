"""The shared usage ledger: one row per use of a model, from every agent on every machine.

Spec: docs/USAGE_LEDGER.md. The aim: token use across all models, providers, overseers,
subagents and lane agents, kept as one steady ledger with the work moments noted beside it.

Two record kinds, both plain dicts so any agent (a Claude overseer, a Devin lane, a cloud
session, a bot reached only by mail) can write one with `agentflow usage record`:

- a usage ROW: who used what for which job - install, agent, agent_kind, session, parent,
  job, lane, provider, model, tokens_in / tokens_out / cache_read / cache_write, cost_usd
  and cost_basis. `row_id` is the dedupe key: the last row written for an id wins, so a
  source that only reports a running total (a cloud session's lifetime cost) writes the
  same id again with `measure: "cumulative"` and the rollup counts it once.
- a MOMENT: something that happened in the work - a lane starting or ending, a test run,
  a review, a merge, a burst of thread start-ups, a credit reading - so a spend spike can
  be lined up with what was going on at the time.

Everything here is pure: the adapters turn the stores AgentFlow already keeps (budget.json
Claude rows, ledger.jsonl headless runs, free/usage.jsonl, dispatch costs.jsonl) into rows
and moments; agentflow_loop.usage_ledger_io does the file and git work. Nothing here ever
holds a key or a token string - rows carry counts, ids and names only.
"""

from __future__ import annotations

import csv
import io
from collections import defaultdict
from datetime import datetime, timedelta, timezone, tzinfo


SCHEMA = 1

#: What an agent is doing when it spends. Unknown values are kept as given; these are the
#: ones the adapters write and the rollup groups by.
AGENT_KINDS = ("overseer", "subagent", "lane", "interactive", "routine", "thread",
               "review", "eval", "bot", "chat")

#: How a row's cost_usd relates to money: "api" was billed per token, "credits" drew a
#: prepaid balance (OpenRouter, Devin), "subscription" is an API-equivalent estimate of
#: flat-plan use (Claude Max), "promo-credit" drew a free promotional balance (Claude
#: Duet), "free" cost nothing, "unknown" no price.
COST_BASES = ("api", "credits", "subscription", "promo-credit", "free", "unknown")

MOMENT_KINDS = ("lane_start", "lane_end", "test_run", "review", "merge", "pr_open",
                "thread_burst", "credit_reading", "deploy", "note")

_INT_FIELDS = ("tokens_in", "tokens_out", "cache_read", "cache_write")
#: "measured": read from a store or a running total as it happened. "estimated": written
#: afterwards (a backfill) or apportioned by a rule, so analytics can keep it apart.
QUALITIES = ("measured", "estimated")

_STR_FIELDS = ("install", "agent", "agent_kind", "session", "parent", "job", "lane",
               "provider", "model", "cost_basis", "measure", "ref", "source", "quality")
_ROLLUP_KEYS = ("agent", "agent_kind", "install", "provider", "model", "lane", "job",
                "day", "source", "cost_basis", "quality", "cost_source", "tier")

#: A ledger row is counts and names. These keys never belong in one - a record carrying
#: any of them is refused rather than scrubbed, so a caller bug can't leak a secret.
_FORBIDDEN_KEYS = {"api_key", "apikey", "key", "token", "secret", "password",
                   "authorization", "bearer", "access_token", "refresh_token"}


def _as_int(value) -> int:
    if isinstance(value, bool):
        return 0
    try:
        return max(0, int(float(value)))
    except (TypeError, ValueError):
        return 0


def _as_cost(value) -> float | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _ts(value) -> str:
    """An ISO timestamp string, or "" when the value cannot be read as one."""
    if isinstance(value, datetime):
        return value.isoformat(timespec="seconds")
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return ""
    return text


def local_ts(value) -> str:
    """A store's time as UTC ISO. Several local stores stamp `datetime.now()` with no
    zone, which is this machine's local time, not UTC; such a value is read as local
    here. A value that carries a zone is kept as it is."""
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text
    if dt.tzinfo is None:
        dt = dt.astimezone()
    return dt.astimezone(timezone.utc).isoformat()


def parse_ts(value) -> datetime | None:
    """An aware datetime (naive values are taken as UTC), or None."""
    text = _ts(value)
    if not text:
        return None
    dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def normalize_row(raw) -> dict | None:
    """A well-formed usage row, or None. Needs `row_id` and a readable `ts`; every other
    field defaults. Refuses a record carrying a credential-shaped key."""
    if not isinstance(raw, dict):
        return None
    if _FORBIDDEN_KEYS & {str(k).lower() for k in raw}:
        return None
    row_id = str(raw.get("row_id") or "").strip()
    ts = _ts(raw.get("ts"))
    if not row_id or not ts:
        return None
    row = {"v": SCHEMA, "ts": ts, "row_id": row_id}
    for f in _STR_FIELDS:
        row[f] = str(raw.get(f) or "").strip()
    for f in _INT_FIELDS:
        row[f] = _as_int(raw.get(f))
    row["cost_usd"] = _as_cost(raw.get("cost_usd"))
    if not row["cost_basis"]:
        row["cost_basis"] = "unknown"
    if row["measure"] not in ("delta", "cumulative"):
        row["measure"] = "delta"
    if row["quality"] not in QUALITIES:
        row["quality"] = "measured"
    row["calls"] = _as_int(raw.get("calls")) or 1
    minutes = _as_cost(raw.get("minutes"))
    if minutes is not None:
        row["minutes"] = round(max(0.0, minutes), 2)
    # Who filled an empty cost (e.g. "genai-prices@0.3.0"). Written only when set, so a
    # row nothing filled keeps exactly the shape it had before the field existed.
    cost_source = str(raw.get("cost_source") or "").strip()
    if cost_source and row["cost_usd"] is not None:
        row["cost_source"] = cost_source
    # List-price value of free-tier use (genai-prices): kept apart from cost_usd, which is
    # actual spend and stays $0 for free rows. Written only when set (same reason).
    list_value = _as_cost(raw.get("list_value_usd"))
    if list_value:
        row["list_value_usd"] = round(max(0.0, list_value), 6)
    return row


def normalize_moment(raw) -> dict | None:
    """A well-formed moment, or None. Needs `ts` and `kind`."""
    if not isinstance(raw, dict):
        return None
    if _FORBIDDEN_KEYS & {str(k).lower() for k in raw}:
        return None
    ts = _ts(raw.get("ts"))
    kind = str(raw.get("kind") or "").strip()
    if not ts or not kind:
        return None
    out = {"v": SCHEMA, "ts": ts, "kind": kind}
    for f in ("install", "actor", "lane", "job", "ref", "note", "moment_id"):
        out[f] = str(raw.get(f) or "").strip()
    out["value"] = _as_cost(raw.get("value"))
    if not out["moment_id"]:
        out["moment_id"] = f"{kind}:{ts}:{out['actor']}:{out['job']}:{out['ref']}"
    return out


def latest_by_id(rows) -> list[dict]:
    """One row per row_id: the newest by ts (ties: the later one in the input). This is
    what makes a cumulative snapshot count once and a re-collected row never double."""
    best: dict[str, tuple[datetime, int, dict]] = {}
    for i, row in enumerate(rows or []):
        n = normalize_row(row)
        if n is None:
            continue
        key = (parse_ts(n["ts"]), i)
        prev = best.get(n["row_id"])
        if prev is None or key >= prev[:2]:
            best[n["row_id"]] = (key[0], key[1], n)
    return [entry[2] for entry in sorted(best.values(), key=lambda e: (e[0], e[1]))]


def compact(rows) -> list[dict]:
    """What a ledger needs to keep: a delta row's newest copy per row_id, and every
    distinct (row_id, ts) point of a cumulative row - the running-total series that
    reconcile() turns into spend per window. Sorted by ts."""
    deltas, points = [], {}
    for row in rows or []:
        n = normalize_row(row)
        if n is None:
            continue
        if n["measure"] == "cumulative":
            points[(n["row_id"], n["ts"])] = n
        else:
            deltas.append(n)
    out = latest_by_id(deltas) + list(points.values())
    return sorted(out, key=lambda r: parse_ts(r["ts"]))


_NUM_FIELDS = ("tokens_in", "tokens_out", "cache_read", "cache_write")


def _dropped(prev: dict, cur: dict, last_cost: float | None) -> bool:
    """Did the running total go down, so `cur` starts a new series (a reset, or a new
    session under the same id)? The cost decides when `cur` and an earlier point of the
    series (`last_cost`, the last one that carried a cost) both carry one; otherwise any
    token count falling below the point before does."""
    cc = cur["cost_usd"]
    if last_cost is not None and cc is not None:
        return cc < last_cost
    return any(cur[f] < prev[f] for f in _NUM_FIELDS)


def as_increments(rows) -> list[dict]:
    """Rows a rollup can add up: the newest copy of each delta row, and each point of a
    cumulative series turned into its increase over the point before (the first point
    keeps its whole value - what the session had spent by then; a drop starts a new
    series). So "since Monday" counts only what a running total grew since Monday.
    Token counts are differenced on their own, so a series that carries no cost still
    counts each token once; the cost is differenced against the last point of the series
    that carried one, so a point with no cost in between does not break it."""
    out, series = [], defaultdict(list)
    for r in compact(rows):
        if r["measure"] == "cumulative":
            series[r["row_id"]].append(r)
        else:
            out.append(r)
    for points in series.values():
        points.sort(key=lambda r: parse_ts(r["ts"]))
        prev, last_cost = None, None
        for p in points:
            inc = dict(p)
            cc = p["cost_usd"]
            if prev is not None and _dropped(prev, p, last_cost):
                last_cost = None                    # a new series: no cost before it
            elif prev is not None:
                for f in _NUM_FIELDS:
                    inc[f] = max(0, p[f] - prev[f])
                if last_cost is not None and cc is not None:
                    inc["cost_usd"] = round(cc - last_cost, 6)
                pm, cm = prev.get("minutes"), p.get("minutes")
                if pm is not None and cm is not None and cm >= pm:
                    inc["minutes"] = round(cm - pm, 2)
                inc["calls"] = 0
            out.append(inc)
            prev = p
            if cc is not None:
                last_cost = cc
    return sorted(out, key=lambda r: parse_ts(r["ts"]))


def latest_moments(moments) -> list[dict]:
    seen: dict[str, dict] = {}
    for m in moments or []:
        n = normalize_moment(m)
        if n is not None:
            seen[n["moment_id"]] = n
    return sorted(seen.values(), key=lambda m: parse_ts(m["ts"]))


# ---- lineage: subagents roll up to the job and lane of the work that spawned them --------

def resolve_lineage(rows: list[dict]) -> list[dict]:
    """Copies of the rows with `job` and `lane` filled from the nearest ancestor that has
    them (a subagent inherits its parent session's job and lane), and `root` set to the
    top-level session of each row's agent tree. Cycles stop the walk."""
    by_session: dict[str, dict] = {}
    for r in rows:
        s = r.get("session") or ""
        if not s:
            continue
        cur = by_session.setdefault(s, {"parent": "", "job": "", "lane": ""})
        for f in ("parent", "job", "lane"):
            if not cur[f] and r.get(f):
                cur[f] = r[f]

    def walk(session: str, field: str) -> str:
        seen = set()
        while session and session not in seen:
            seen.add(session)
            node = by_session.get(session)
            if node is None:
                return ""
            if node[field]:
                return node[field]
            session = node["parent"]
        return ""

    def root(session: str, parent: str) -> str:
        seen = set()
        cur = session or ""
        nxt = parent
        while nxt and nxt not in seen:
            seen.add(nxt)
            cur = nxt
            node = by_session.get(nxt)
            nxt = node["parent"] if node else ""
        return cur

    out = []
    for r in rows:
        c = dict(r)
        if not c.get("job"):
            c["job"] = walk(c.get("parent") or "", "job")
        if not c.get("lane"):
            c["lane"] = walk(c.get("parent") or "", "lane")
        c["root"] = root(c.get("session") or "", c.get("parent") or "")
        out.append(c)
    return out


# ---- rollup ---------------------------------------------------------------------------------

def _within(row_ts: str, since: datetime | None, until: datetime | None) -> bool:
    dt = parse_ts(row_ts)
    if dt is None:
        return False
    if since is not None and dt < since:
        return False
    if until is not None and dt >= until:
        return False
    return True


def rollup(rows, by: tuple[str, ...] = ("agent",), since: datetime | None = None,
           until: datetime | None = None) -> list[dict]:
    """Totals per group, biggest est. cost first. `by` names fields from _ROLLUP_KEYS plus
    "root"; "day" is the row's UTC date; "tier" is step_tiers.tier_of
    (a, b, c, unknown). Each group carries calls, the four token counts,
    cost_usd (rows with no cost add nothing and are counted as `unpriced`) and a
    cost-by-basis split, because a Max-plan estimate and a billed dollar are not the same
    money. Rows are deduped by row_id and run through resolve_lineage first."""
    for key in by:
        if key not in _ROLLUP_KEYS and key != "root":
            raise ValueError(f"unknown rollup key {key!r}")
    rows = resolve_lineage(as_increments(rows))
    groups: dict[tuple, dict] = {}
    for r in rows:
        if not _within(r["ts"], since, until):
            continue
        r = dict(r)
        r["day"] = parse_ts(r["ts"]).astimezone(timezone.utc).date().isoformat()
        if "tier" in by:
            from agentflow_budget.step_tiers import tier_of
            r["tier"] = tier_of(r)
        key = tuple(r.get(k) or "" for k in by)
        g = groups.get(key)
        if g is None:
            g = groups[key] = {**dict(zip(by, key)), "rows": 0, "calls": 0,
                               "tokens_in": 0, "tokens_out": 0, "cache_read": 0,
                               "cache_write": 0, "minutes": 0.0, "cost_usd": 0.0, "unpriced": 0,
                               "estimated_usd": 0.0, "by_basis": defaultdict(float)}
        g["rows"] += 1
        g["calls"] += r["calls"]
        for f in _INT_FIELDS:
            g[f] += r[f]
        g["minutes"] += float(r.get("minutes") or 0.0)
        if r["cost_usd"] is None:
            g["unpriced"] += 1
        else:
            g["cost_usd"] += r["cost_usd"]
            g["by_basis"][r["cost_basis"]] += r["cost_usd"]
            if r["quality"] == "estimated":
                g["estimated_usd"] += r["cost_usd"]
        if r.get("list_value_usd"):                  # free-tier use at list price
            g["list_value_usd"] = g.get("list_value_usd", 0.0) + r["list_value_usd"]
    out = []
    for g in groups.values():
        if "list_value_usd" in g:
            g["list_value_usd"] = round(g["list_value_usd"], 6)
        g["by_basis"] = {k: round(v, 6) for k, v in sorted(g["by_basis"].items())}
        g["cost_usd"] = round(g["cost_usd"], 6)
        g["estimated_usd"] = round(g["estimated_usd"], 6)
        g["minutes"] = round(g["minutes"], 2)
        out.append(g)
    out.sort(key=lambda g: (-g["cost_usd"], -(g["tokens_in"] + g["tokens_out"]
                                               + g["cache_read"] + g["cache_write"])))
    return out


def rollup_text(groups: list[dict], by: tuple[str, ...], limit: int = 40) -> str:
    """A fixed-width table: one line per group."""
    if not groups:
        return "no usage rows in range"
    head = " | ".join(by) + " | rows | in | out | cache r/w | min | est $ | basis"
    lines = [head]
    for g in groups[:limit]:
        names = " | ".join(str(g.get(k) or "-") for k in by)
        basis = ", ".join(f"{k} {v:.2f}" for k, v in g["by_basis"].items()) or "-"
        unp = f" (+{g['unpriced']} unpriced)" if g["unpriced"] else ""
        if g["estimated_usd"]:
            unp += f" (est. {g['estimated_usd']:.2f})"
        if g.get("list_value_usd"):
            unp += f" (free, list {g['list_value_usd']:.2f})"
        lines.append(f"{names} | {g['rows']} | {_fmt(g['tokens_in'])} | "
                     f"{_fmt(g['tokens_out'])} | {_fmt(g['cache_read'])}/"
                     f"{_fmt(g['cache_write'])} | {g['minutes']:.0f} | "
                     f"{g['cost_usd']:.2f}{unp} | {basis}")
    if len(groups) > limit:
        lines.append(f"... {len(groups) - limit} more groups")
    return "\n".join(lines)


def _fmt(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1e6:.1f}M"
    if n >= 1_000:
        return f"{n / 1e3:.1f}K"
    return str(n)


# ---- reconcile: a balance-reading series against the rows and moments ----------------------

def reconcile(readings: list[dict], rows=None, moments=None,
              cost_basis: str = "promo-credit") -> list[dict]:
    """One window per pair of consecutive readings of a balance (moments of kind
    credit_reading, value = what is left): how much went, over how long, the burn per hour,
    the work moments inside the window, and what the ledger's rows of `cost_basis` say
    was spent inside it. A cumulative row (a session's running total) is turned into the
    difference between its last value inside the window and its last value before it.
    A reading higher than the one before it starts a new series (a reset or a top-up)."""
    reads = sorted((m for m in (normalize_moment(r) for r in readings or [])
                    if m and m["kind"] == "credit_reading" and m["value"] is not None),
                   key=lambda m: parse_ts(m["ts"]))
    norm_moments = [m for m in latest_moments(moments or []) if m["kind"] != "credit_reading"]
    all_rows = [r for r in compact(rows or []) if r["cost_basis"] == cost_basis]
    windows = []
    for a, b in zip(reads, reads[1:]):
        t0, t1 = parse_ts(a["ts"]), parse_ts(b["ts"])
        hours = (t1 - t0).total_seconds() / 3600
        used = a["value"] - b["value"]
        w = {"from": a["ts"], "to": b["ts"], "hours": round(hours, 3),
             "left_from": a["value"], "left_to": b["value"]}
        if used < 0:
            w.update({"used_usd": None, "usd_per_hour": None, "note": "reset or top-up"})
            windows.append(w)
            continue
        w["used_usd"] = round(used, 2)
        w["usd_per_hour"] = round(used / hours, 2) if hours > 0 else None
        w["moments"] = [{"ts": m["ts"], "kind": m["kind"], "actor": m["actor"],
                         "lane": m["lane"], "job": m["job"], "ref": m["ref"]}
                        for m in norm_moments if t0 <= parse_ts(m["ts"]) < t1]
        w["ledger_usd"] = round(_spent_in(all_rows, t0, t1), 2)
        windows.append(w)
    return windows


def _spent_in(rows: list[dict], t0: datetime, t1: datetime) -> float:
    total = 0.0
    series: dict[str, list[tuple[datetime, float]]] = defaultdict(list)
    for r in rows:
        dt = parse_ts(r["ts"])
        if r["cost_usd"] is None or dt is None:
            continue
        if r["measure"] == "cumulative":
            series[r["row_id"]].append((dt, r["cost_usd"]))
        elif t0 <= dt < t1:
            total += r["cost_usd"]
    for points in series.values():
        points.sort()
        before = [v for t, v in points if t < t0]
        inside = [v for t, v in points if t0 <= t < t1]
        if inside and before:
            total += max(0.0, inside[-1] - before[-1])
        # A series first seen inside the window has no baseline: its spend before the
        # window can't be told apart, so it adds nothing rather than a wrong number.
    return total


class _USEastern(tzinfo):
    """America/New_York without a tz database (Windows Pythons have none unless the
    tzdata package is installed): EST, and EDT from the second Sunday of March 2:00 to
    the first Sunday of November 2:00 (the US rule since 2007)."""

    @staticmethod
    def _sunday(year: int, month: int, nth: int) -> datetime:
        first = datetime(year, month, 1)
        return first + timedelta(days=(6 - first.weekday()) % 7 + 7 * (nth - 1))

    def utcoffset(self, dt):
        return timedelta(hours=-4) if self.dst(dt) else timedelta(hours=-5)

    def dst(self, dt):
        if dt is None:
            return timedelta(0)
        naive = dt.replace(tzinfo=None)
        start = self._sunday(naive.year, 3, 2) + timedelta(hours=2)
        end = self._sunday(naive.year, 11, 1) + timedelta(hours=2)
        return timedelta(hours=1) if start <= naive < end else timedelta(0)

    def tzname(self, dt):
        return "EDT" if self.dst(dt) else "EST"


def zone(name: str) -> tzinfo:
    """A tzinfo for `name`: the tz database when Python has one, else a built-in
    America/New_York rule. Any other name with no tz database is a clear ValueError."""
    try:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            pass
    except ImportError:
        pass
    if name in ("America/New_York", "US/Eastern", "ET"):
        return _USEastern()
    raise ValueError(f"no time zone data for {name!r} here; pass a fixed --utc-offset "
                     "or install the tzdata package")


def credit_csv_moments(text: str, install: str = "duet-cloud", actor: str = "",
                       utc_offset_hours: float | None = None,
                       tz_name: str = "America/New_York") -> list[dict]:
    """Credit readings from a credit-log CSV (timestamp_et,left_usd,week_budget_usd,...).
    Its times are local wall-clock times in `tz_name` (daylight saving handled), unless
    a fixed `utc_offset_hours` is given. Bad lines are skipped."""
    if utc_offset_hours is not None:
        tz = timezone(timedelta(hours=utc_offset_hours))
    else:
        tz = zone(tz_name)
    out = []
    for rec in csv.DictReader(io.StringIO(text or "")):
        try:
            dt = datetime.strptime((rec.get("timestamp_et") or "").strip(), "%Y-%m-%d %H:%M")
            left = float(rec.get("left_usd"))
        except (TypeError, ValueError):
            continue
        m = normalize_moment({"ts": dt.replace(tzinfo=tz).isoformat(timespec="seconds"),
                              "kind": "credit_reading", "install": install, "actor": actor,
                              "value": left, "ref": "claude-duet-credit"})
        if m:
            out.append(m)
    return out
