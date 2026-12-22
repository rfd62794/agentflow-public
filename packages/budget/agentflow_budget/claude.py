"""Claude usage reader: transcripts, weighted units, 5-hour blocks, calibration.

All times are timezone-aware datetimes in the machine's local zone. No zoneinfo:
this machine has no tz database. Every function that needs "now" takes it (or a
cutoff derived from it) as a parameter.
"""

from __future__ import annotations

import dataclasses
import json
import re
import statistics
from bisect import bisect_right
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from . import lineage, transcripts
from . import weights as weights_mod
from .weights import DEFAULT_WEIGHTS, base_units, family, units as weighted_units

RETENTION = timedelta(days=8)
SEEN_KEEP = 5000
SAMPLES_KEEP = 10
BLOCK_HOURS = 5
PAIRS_KEEP = 30
WEEK_DAYS = 7
LIFT_GRACE = timedelta(seconds=60)
WINDOW_SPAN = {"five_hour": timedelta(hours=BLOCK_HOURS),
               "seven_day": timedelta(days=WEEK_DAYS)}

_PREFIX = "You've hit your "
_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun",
     "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}

# An entrypoint value a plain interactive session never carries. Anything else
# that is set marks a non-interactive run; when it does not name the overseer the
# run is counted as dispatched (spec L2: "if it cannot be told apart").
_INTERACTIVE_ENTRYPOINTS = {"", "cli", "interactive"}
_HEADLESS_PERMISSION_MODES = {"auto", "bypasspermissions", "plan"}


@dataclass(frozen=True)
class Usage:
    ts: datetime
    msg_id: str
    model: str
    units: float
    session_id: str = ""
    project: str = ""
    kind: str = "interactive"
    task: str = ""
    input_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0
    output_tokens: int = 0
    # v3 lineage (agent totals spec T1; lineage.py):
    source: str = ""               # reader that wrote the row
    parent_id: str = ""            # spawning agent/session; "" = top-level
    work_id: str = ""              # directive slug | session:<id> | loop:<install>:<task>
    parent_confidence: str = ""    # "linked" | "inferred" | ""

    def raw(self) -> dict:
        return {"input_tokens": self.input_tokens,
                "cache_creation_input_tokens": self.cache_creation_input_tokens,
                "cache_read_input_tokens": self.cache_read_input_tokens,
                "output_tokens": self.output_tokens}


@dataclass(frozen=True)
class Limit:
    ts: datetime
    kind: str
    reset_at: datetime | None
    text: str
    source: str = ""        # "error" | "runtime" (devin_sessions, genuine) | "" (unvalidated)
    family: str | None = None   # the session's model family, when the kind does not name one


@dataclass
class Block:
    start: datetime
    end: datetime
    units: float
    limit: Limit | None


def to_local(s: str) -> datetime:
    """UTC ISO string (or any ISO with offset) -> aware local datetime."""
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone()


def project_slug(cwd) -> str:
    """The `~/.claude/projects/<slug>` folder name for a working directory: every
    non-alphanumeric character becomes '-' (C:\\Github\\AgentFlow -> C--Github-AgentFlow)."""
    return re.sub(r"[^A-Za-z0-9]", "-", str(cwd))


def _hour(h: int, ap: str) -> int:
    return h % 12 + (12 if ap == "p" else 0)


def reset_from_text(text: str, ts: datetime) -> datetime | None:
    """reset_at from "resets <when>" as in parse_limit; None when absent/unparseable.

    The zone in parentheses is ignored: the clock time is read as local time.
    """
    m = re.search(r"\bresets\b[:\s]+(.+?)\s*(?:\(|$)", text)
    if not m:
        return None
    when = m.group(1).strip()
    md = re.match(
        r"([A-Za-z]{3,9})\.?\s+(\d{1,2}),?\s+(\d{1,2})(?::(\d{2}))?\s*([ap])\.?m\.?",
        when, re.I)
    if md:
        mon = _MONTHS.get(md.group(1).lower()[:3])
        if mon is None:
            return None
        try:
            cand = ts.replace(month=mon, day=int(md.group(2)),
                              hour=_hour(int(md.group(3)), md.group(5).lower()),
                              minute=int(md.group(4) or 0), second=0, microsecond=0)
            if cand < ts:
                cand = cand.replace(year=cand.year + 1)
        except ValueError:
            return None
        return cand
    mt = re.match(r"(\d{1,2})(?::(\d{2}))?\s*([ap])\.?m\.?", when, re.I)
    if mt:
        cand = ts.replace(hour=_hour(int(mt.group(1)), mt.group(3).lower()),
                          minute=int(mt.group(2) or 0), second=0, microsecond=0)
        if cand < ts:
            cand += timedelta(days=1)
        return cand
    return None


def parse_limit(text: str, ts: datetime) -> Limit | None:
    """None unless text starts with "You've hit your ". kind = the words before
    " limit" ("session", "weekly", "monthly spend", ...), lowercased, with a
    model family normalised to its name ("You've hit your Opus limit" -> "opus").
    "monthly spend" with no "resets": reset_at = 00:00 on the 1st of the next
    month. Anything unparseable: reset_at None."""
    if not text.startswith(_PREFIX):
        return None
    rest = text[len(_PREFIX):]
    kind = rest.split(" limit", 1)[0].strip().lower()
    if not kind:
        return None
    for fam in DEFAULT_WEIGHTS:
        if fam in kind:
            kind = fam
            break
    reset_at = reset_from_text(text, ts)
    if reset_at is None and kind == "monthly spend" and "resets" not in text:
        first = ts.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        reset_at = (first.replace(year=first.year + 1, month=1)
                    if first.month == 12 else first.replace(month=first.month + 1))
    return Limit(ts=ts, kind=kind, reset_at=reset_at, text=text)


def _kind(obj: dict, project: str, filename: str) -> str:
    """Spec L2, in the directive's precedence order."""
    if filename.startswith("agent-") or obj.get("isSidechain") is True:
        return "subagent"
    if obj.get("cron") is not None or obj.get("scheduledTaskId") is not None:
        return "loop"
    if "worktrees" in project:
        return "dispatched"
    entry = str(obj.get("entrypoint") or "").lower()
    perm = str(obj.get("permissionMode") or "").lower()
    if "overseer" in entry or "overseer" in perm:
        return "overseer"
    if entry not in _INTERACTIVE_ENTRYPOINTS or perm in _HEADLESS_PERMISSION_MODES:
        # A headless run that does not name the overseer cannot be told apart
        # from a dispatched one (spec L2).
        return "dispatched"
    return "interactive"


def scan(roots: list[Path], state: dict, since: datetime,
         weights: dict = DEFAULT_WEIGHTS, install: str = "") -> tuple[list[Usage], list[Limit]]:
    """Read new lines from every *.jsonl under roots (rglob) whose mtime >= since.

    state["files"][str(path)] = {"size": int, "offset": int} lets a later call read
    only what was appended; a file that shrank is read again from 0.
    state["seen"] holds message ids already counted (keep only the newest 5000).
    Events are kept in state for the retention window: state["usages"] as v2 row
    dicts (ts, msg_id, session_id, project, model, kind, units, the four raw
    token counts, and task when the row carries one) and state["limits"] as
    [iso_ts, kind, iso_reset|None, text, family|None] (old 4-element entries
    load with family None); anything older than `since` is dropped.
    Mutates state; returns only NEW events.
    """
    files = state.setdefault("files", {})
    seen_list = state.setdefault("seen", [])
    seen = set(seen_list)
    usages_st = state.setdefault("usages", [])
    limits_st = state.setdefault("limits", [])
    known_limits = {tuple(e) for e in limits_st}

    new_usages: list[Usage] = []
    new_limits: list[Limit] = []

    for root in roots:
        root = Path(root)
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*.jsonl")):
            try:
                st = path.stat()
            except OSError:
                continue
            if st.st_mtime < since.timestamp():
                continue
            offset = files.get(str(path), {}).get("offset", 0)
            # The family of the most recent non-"<synthetic>" assistant message
            # in this file tags rate-limit lines, which name no model. Persisted
            # beside the offset so a limit appended after an earlier scan keeps it.
            file_family = files.get(str(path), {}).get("family")
            if st.st_size < offset:
                offset = 0
            try:
                with open(path, "rb") as f:
                    f.seek(offset)
                    raw = f.read()
            except OSError:
                continue
            consume = len(raw)
            if raw and not raw.endswith(b"\n"):
                # hold back a trailing partial line unless it is complete JSON
                idx = raw.rfind(b"\n")
                tail = raw[idx + 1:]
                try:
                    json.loads(tail.decode("utf-8"))
                except Exception:
                    consume = idx + 1 if idx >= 0 else 0
            files[str(path)] = {"size": st.st_size, "offset": offset + consume}
            # The project is the first directory under the root: a subagent transcript
            # lives at <project>/<parent-session>/subagents/agent-<id>.jsonl, where
            # path.parent.name would read "subagents".
            project, _parent = lineage.claude_layout(path, root)
            filename = path.name
            for line in raw[:consume].decode("utf-8", "replace").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(obj, dict) or obj.get("type") != "assistant":
                    continue
                try:
                    ts = to_local(obj["timestamp"])
                except (KeyError, TypeError, ValueError):
                    continue
                msg = obj.get("message") or {}
                if obj.get("error") == "rate_limit":
                    for item in msg.get("content") or []:
                        if isinstance(item, dict) and item.get("type") == "text":
                            lim = parse_limit(item.get("text") or "", ts)
                            if lim is None:
                                continue
                            fam = (file_family if lim.kind not in DEFAULT_WEIGHTS
                                   else None)
                            if fam is not None:
                                lim = dataclasses.replace(lim, family=fam)
                            entry = [lim.ts.isoformat(), lim.kind,
                                     lim.reset_at.isoformat() if lim.reset_at else None,
                                     lim.text, fam]
                            if tuple(entry) not in known_limits:
                                known_limits.add(tuple(entry))
                                limits_st.append(entry)
                                new_limits.append(lim)
                model = msg.get("model") or ""
                if model and model != "<synthetic>":
                    file_family = family(model)
                usage = msg.get("usage")
                if isinstance(usage, dict):
                    msg_id = msg.get("id") or ""
                    if not msg_id or msg_id not in seen:
                        u = weighted_units(usage, model, weights)
                        if msg_id:
                            seen.add(msg_id)
                            seen_list.append(msg_id)
                        session_id = str(obj.get("sessionId") or path.stem)
                        kind = _kind(obj, project, filename)
                        task = str(obj.get("scheduledTaskId") or obj.get("cron") or "")
                        lin = lineage.claude(path, root, session_id, kind, task, install)
                        row = Usage(
                            ts=ts, msg_id=msg_id, model=model, units=u,
                            session_id=session_id,
                            project=project,
                            kind=kind,
                            task=task,
                            source=lin.source, parent_id=lin.parent_id,
                            work_id=lin.work_id, parent_confidence=lin.parent_confidence,
                            input_tokens=int(usage.get("input_tokens") or 0),
                            cache_creation_input_tokens=int(
                                usage.get("cache_creation_input_tokens") or 0),
                            cache_read_input_tokens=int(
                                usage.get("cache_read_input_tokens") or 0),
                            output_tokens=int(usage.get("output_tokens") or 0))
                        new_usages.append(row)
                        record = {
                            "ts": row.ts.isoformat(), "msg_id": row.msg_id,
                            "session_id": row.session_id, "project": row.project,
                            "model": row.model, "kind": row.kind, "units": row.units,
                            "input_tokens": row.input_tokens,
                            "cache_creation_input_tokens": row.cache_creation_input_tokens,
                            "cache_read_input_tokens": row.cache_read_input_tokens,
                            "output_tokens": row.output_tokens,
                            "source": row.source, "parent_id": row.parent_id,
                            "work_id": row.work_id,
                            "parent_confidence": row.parent_confidence,
                        }
                        if lin.parent_id and path.stem != session_id:
                            # A nested subagent's transcript names the agent (agent-<id>);
                            # the rollup tells subagents of one session apart by it.
                            record["agent"] = path.stem
                        if row.task:
                            record["task"] = row.task
                        usages_st.append(record)
                        transcripts.record_turn(state, path.stem, project, lin, row)
            if file_family is not None:
                files[str(path)]["family"] = file_family

    state["usages"] = [e for e in usages_st
                       if to_local(e["ts"] if isinstance(e, dict) else e[0]) >= since]
    # Legacy flat agent-*.jsonl carry no directory linkage: link each to the one
    # session active around it, marked "inferred" (spec T3), and carry that onto the
    # rows this call returns.
    lineage.infer_flat_parents([e for e in state["usages"] if isinstance(e, dict)])
    inferred = {e["msg_id"]: e for e in state["usages"]
                if isinstance(e, dict) and e.get("parent_confidence") == "inferred"}
    new_usages = [dataclasses.replace(u, parent_id=inferred[u.msg_id]["parent_id"],
                                      work_id=inferred[u.msg_id]["work_id"],
                                      parent_confidence="inferred")
                  if u.msg_id in inferred else u for u in new_usages]
    state["limits"] = [e for e in limits_st if to_local(e[0]) >= since]
    state["seen"] = seen_list[-SEEN_KEEP:]
    transcripts._prune_context(state)
    new_usages.sort(key=lambda u: u.ts)
    new_limits.sort(key=lambda l: l.ts)
    return new_usages, new_limits


def usage_from_row(e) -> Usage | None:
    """One state['usages'] row -> Usage; tolerates a stray v1 [ts, units] pair."""
    try:
        if isinstance(e, dict):
            return Usage(
                ts=to_local(e["ts"]), msg_id=str(e.get("msg_id") or ""),
                model=str(e.get("model") or ""), units=float(e.get("units") or 0.0),
                session_id=str(e.get("session_id") or ""),
                project=str(e.get("project") or ""),
                kind=str(e.get("kind") or "interactive"),
                task=str(e.get("task") or ""),
                input_tokens=int(e.get("input_tokens") or 0),
                cache_creation_input_tokens=int(e.get("cache_creation_input_tokens") or 0),
                cache_read_input_tokens=int(e.get("cache_read_input_tokens") or 0),
                output_tokens=int(e.get("output_tokens") or 0),
                source=str(e.get("source") or ""),
                parent_id=str(e.get("parent_id") or ""),
                work_id=str(e.get("work_id") or ""),
                parent_confidence=str(e.get("parent_confidence") or ""))
        if isinstance(e, (list, tuple)) and len(e) >= 2:
            return Usage(ts=to_local(e[0]), msg_id="", model="", units=float(e[1]))
    except (KeyError, TypeError, ValueError):
        pass
    return None


def live_limits(limits: list[Limit], usages: list[Usage]) -> list[Limit]:
    """The limits that still bind. A limit message is a claim about one moment;
    later real usage is evidence it lifted. A family kind (a key of
    DEFAULT_WEIGHTS, e.g. "opus") lifts on any usage of that family more than
    LIFT_GRACE after limit.ts; any other kind ("weekly", "session", ...) lifts
    on any usage past the grace. Rows with model "<synthetic>" or units == 0
    never lift - the rate-limit message itself lands as a synthetic row, and a
    zero-unit row carries no evidence of served capacity. Order preserved;
    pure, no I/O. Callers filter at read time; the state file keeps every
    limit for audit."""
    real = [u for u in usages if u.model != "<synthetic>" and u.units != 0]
    out = []
    for lim in limits:
        bound = lim.ts + LIFT_GRACE
        if lim.kind in DEFAULT_WEIGHTS:
            lifted = any(u.ts > bound and family(u.model) == lim.kind for u in real)
        else:
            lifted = any(u.ts > bound for u in real)
        if not lifted:
            out.append(lim)
    return out


def blocks(usages: list[Usage], limits: list[Limit]) -> list[Block]:
    """5-hour windows, oldest first. A block starts at the first usage after the
    previous block's end, floored to the hour; it ends 5 h later. A "session"
    Limit whose ts falls in a block sets that block's limit, and its reset_at
    (when not None) becomes the block's end. A limited block's units are counted
    up to the limit's ts."""
    usages = sorted(usages, key=lambda u: u.ts)
    sess = sorted((l for l in limits if l.kind == "session"), key=lambda l: l.ts)
    out: list[Block] = []
    i, n = 0, len(usages)
    while i < n:
        start = usages[i].ts.replace(minute=0, second=0, microsecond=0)
        end = start + timedelta(hours=BLOCK_HOURS)
        lim = next((l for l in sess if start <= l.ts < end), None)
        if lim is not None and lim.reset_at is not None:
            if lim.reset_at > usages[i].ts:
                end = lim.reset_at
            else:
                # The window had already reset before this usage (seen live: a limit logged by
                # one session, used by another after its reset). Without this the loop below
                # never advances and blocks() hangs.
                lim = None
        total = 0.0
        j = i
        while j < n and usages[j].ts < end:
            if lim is None or usages[j].ts <= lim.ts:
                total += usages[j].units
            j += 1
        out.append(Block(start=start, end=end, units=total, limit=lim))
        i = j
    return out


def capacity(state: dict, blocks: list[Block], default: float | None) -> float | None:
    """Every block with a session limit is a sample: its units up to the limit's
    ts. Record new samples in state["samples"] (keep the newest 10, keyed by the
    limit's ts so a rescan never double-counts). Return the median of the
    samples, else `default`."""
    samples = state.setdefault("samples", {})
    for b in blocks:
        if b.limit is not None:
            samples[b.limit.ts.isoformat()] = b.units
    if len(samples) > SAMPLES_KEEP:
        for k in sorted(samples)[:-SAMPLES_KEEP]:
            del samples[k]
    if not samples:
        return default
    return float(statistics.median(samples.values()))


def _epoch(value) -> datetime | None:
    try:
        if value is None:
            return None
        return datetime.fromtimestamp(float(value)).astimezone()
    except (TypeError, ValueError, OSError):
        return None


def _window_start(resets_at: datetime | None, span: timedelta, fallback_end: datetime) -> datetime:
    """Window bound per spec L3: resets_at - span, else the span before the reading."""
    end = resets_at if (resets_at is not None and resets_at > fallback_end) else fallback_end
    return end - span


class _Windows:
    """Prefix sums over usages sorted by ts - total weighted units, per-family
    weighted units (family-limit capacities are measured in the same weighted
    units the ledgers sum) and per-family base units (what the weight fit solves
    on) - so every 'units inside (a, b]' lookup is a bisect, not a rescan."""

    def __init__(self, usages: list[Usage]):
        self.us = sorted(usages, key=lambda u: u.ts)
        self.ts = [u.ts for u in self.us]
        self.total = [0.0]
        self.fam = {f: [0.0] for f in DEFAULT_WEIGHTS}
        self.base = {f: [0.0] for f in DEFAULT_WEIGHTS}
        for u in self.us:
            self.total.append(self.total[-1] + u.units)
            base = base_units(u.raw())
            fam = family(u.model)
            for f in DEFAULT_WEIGHTS:
                self.fam[f].append(self.fam[f][-1] + (u.units if fam == f else 0.0))
                self.base[f].append(self.base[f][-1] + (base if fam == f else 0.0))

    def units(self, a: datetime, b: datetime, fam: str | None = None) -> float:
        arr = self.total if fam is None else self.fam[fam]
        return arr[bisect_right(self.ts, b)] - arr[bisect_right(self.ts, a)]

    def base_units(self, a: datetime, b: datetime, fam: str) -> float:
        arr = self.base[fam]
        return arr[bisect_right(self.ts, b)] - arr[bisect_right(self.ts, a)]


def _pair_window(kind: str) -> tuple[str, timedelta] | None:
    """Which calibration bucket a limit kind fills: session -> five_hour,
    weekly -> seven_day, a model family -> its own 7-day window. Anything else
    (monthly spend, unknown kinds) calibrates nothing."""
    if kind == "session":
        return "five_hour", WINDOW_SPAN["five_hour"]
    if kind == "weekly":
        return "seven_day", WINDOW_SPAN["seven_day"]
    if kind in DEFAULT_WEIGHTS:
        return kind, WINDOW_SPAN["seven_day"]
    return None


def update_pairs(state: dict, snapshots: list[dict], usages: list[Usage],
                 limits: list[Limit]) -> dict:
    """Snapshot calibration (spec L4): every snapshot pairs an official pct with
    the units inside that window -> capacity = units / (pct/100). A limit message
    is a 100% pair. state["pairs"][window] keeps the newest PAIRS_KEEP capacities
    keyed by reading time; returns {window: median capacity}."""
    pairs = state.setdefault("pairs", {})
    win = _Windows(usages)
    for snap in snapshots:
        try:
            ts = to_local(snap["ts"])
        except (KeyError, TypeError, ValueError):
            continue
        for name, span in WINDOW_SPAN.items():
            w = snap.get(name)
            if not isinstance(w, dict) or not w.get("pct"):
                continue
            bucket = pairs.setdefault(name, {})
            key = ts.isoformat()
            if key in bucket:
                continue                     # a re-scan never re-pairs a reading
            start = _window_start(_epoch(w.get("resets_at")), span, ts)
            # (start, ts] - a row exactly at the bound belongs to the prior window
            units_in = win.units(start - timedelta(microseconds=1), ts)
            cap = units_in / (float(w["pct"]) / 100.0)
            if cap > 0:
                bucket[key] = cap
    for lim in limits:
        target = _pair_window(lim.kind)
        if target is None:
            continue
        name, span = target
        bucket = pairs.setdefault(name, {})
        if lim.ts.isoformat() in bucket:
            continue
        start = _window_start(lim.reset_at, span, lim.ts)
        fam = name if name in DEFAULT_WEIGHTS else None
        units_in = win.units(start - timedelta(microseconds=1), lim.ts, fam)
        if units_in > 0:
            bucket[lim.ts.isoformat()] = units_in
    for name, bucket in pairs.items():
        if len(bucket) > PAIRS_KEEP:
            for k in sorted(bucket)[:-PAIRS_KEEP]:
                del bucket[k]
    return {name: float(statistics.median(bucket.values()))
            for name, bucket in pairs.items() if bucket}


def fit_weights(state: dict, snapshots: list[dict], usages: list[Usage]) -> dict | None:
    """Weekly weight fit (spec L4): consecutive seven_day snapshots in the same
    window give a pct delta per family of base-unit deltas; >= FIT_MIN of them
    fit a weights dict, persisted as state["weights_fit"]."""
    reads = []
    for snap in snapshots:
        w = (snap or {}).get("seven_day")
        if not isinstance(w, dict) or w.get("pct") is None:
            continue
        try:
            ts = to_local(snap["ts"])
        except (KeyError, TypeError, ValueError):
            continue
        reads.append((ts, w.get("resets_at"), float(w["pct"])))
    reads.sort(key=lambda r: r[0])
    win = _Windows(usages)
    deltas = []
    prev = None
    for ts, resets, pct in reads:
        if prev is not None and prev[1] == resets:
            by_fam = {f: win.base_units(prev[0], ts, f) for f in DEFAULT_WEIGHTS}
            deltas.append((by_fam, (pct - prev[2]) / 100.0))
        prev = (ts, resets, pct)
    fitted = weights_mod.fit(deltas)
    if fitted is not None:
        state["weights_fit"] = fitted
    return fitted


# ---- transcript reads: live in transcripts.py, re-exported here -----------------------
from .transcripts import (  # noqa: E402,F401
    CTX_SESSIONS_KEEP, CTX_TURNS_KEEP, _message_text, _prune_context, session_turns,
    transcript_context)
