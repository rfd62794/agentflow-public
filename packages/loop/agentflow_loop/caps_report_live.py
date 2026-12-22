"""caps_report_live.py - the live readers behind `agentflow caps report`
(split from caps_report.py for the 600-line ratchet; the spec's API keeps
`caps_report.<name>` as its address through the lazy re-exports there).

Reads the workspace scan, the install's agentflow.log, the dispatch/costs
ledgers, levels.json's held snapshot and the power record; then assembles
verdicts per cap, hours per power mode and waits per priority band. Every
reader is a seam - tests inject; a failed read degrades to a named "unreadable"
fact, never to a crashed report.
"""

from __future__ import annotations

import re
import statistics
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import caps_report
from agentflow_loop.caps_inventory import inventory


def default_seams(settings) -> SimpleNamespace:
    """The real readers: workspace scan, the install's agentflow.log, the
    dispatch/costs ledgers, levels.json's held snapshot and the power record -
    injectable so the report never needs a live workspace in tests."""
    from directive_queue_mcp import config as qconfig, costs, scanner
    return SimpleNamespace(
        scan=lambda: scanner.scan_workspace(Path(settings.workspace)),
        log_lines=lambda: _read_lines(getattr(settings, "log_file", None)),
        runs=lambda: _read_jsonl(Path(qconfig.DISPATCH_LOG_DIR) / "runs.jsonl"),
        costs=lambda: _read_jsonl(costs.costs_path()),
        levels=lambda: _read_json(getattr(settings, "state_dir", Path()) / "levels.json"),
        power_record=lambda: _read_json(
            getattr(settings, "state_dir", Path()) / "power.json"),
    )


def _read_lines(path) -> list[str]:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
    except (OSError, TypeError):
        return []


def _read_json(path) -> dict:
    try:
        import json
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:                                                       # noqa: BLE001
        return {}


def _read_jsonl(path) -> list[dict]:
    out = []
    try:
        import json
        for line in Path(path).read_text(encoding="utf-8",
                                         errors="replace").splitlines():
            line = line.strip()
            if line:
                try:
                    rec = json.loads(line)
                    if isinstance(rec, dict):
                        out.append(rec)
                except ValueError:
                    continue
    except (OSError, TypeError):
        pass
    return out


def _parse_when(text) -> datetime | None:
    """scorecard's `%Y-%m-%d %H:%M` first (queue-log stamps), then ISO (ledger
    stamps like runs.jsonl/costs.jsonl `isoformat(timespec="seconds")`)."""
    from agentflow_loop import scorecard
    got = scorecard._when(str(text or "")[:16])
    if got is not None:
        return got
    try:
        return datetime.fromisoformat(str(text or "")[:19]).replace(tzinfo=None)
    except ValueError:
        return None


def _queue_events(scan_rows) -> list[dict]:
    """Every queue-block status transition, flattened to normalized rows."""
    from agentflow_loop import scorecard
    out = []
    for d in scan_rows or ():
        repo = getattr(d, "repo", "")
        name = getattr(getattr(d, "path", None), "name", "")
        for raw in getattr(d, "queue_log", ()) or ():
            m = scorecard._LINE_RE.match(str(raw).strip().lstrip("- ").strip())
            if not m:
                continue
            out.append({"repo": repo, "file": name,
                        "at": _parse_when(m.group("at")),
                        "actor": (m.group("actor") or "").strip(),
                        "old": m.group("old").strip(), "new": m.group("new").strip(),
                        "note": (m.group("note") or "").strip()})
    return out


_HELD_LINE = re.compile(r"queue maintenance: held=\[(?P<names>[^\]]*)\]")
_REFUSED_LINE = re.compile(r"(?P<key>[\w.-]+/[\w.-]+): "
                           r"(?:dispatch refused|auto-retry refused):?\s*(?P<why>.*)")
_KEY_COLON = re.compile(r"(?P<key>[\w.-]+/[\w.-]+):\s*(?P<why>.+?)\s*$")
_STAMP = re.compile(r"(?P<at>\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?)")
_GAMING = re.compile(r"entering gaming power mode")
_NORMAL = re.compile(r"restoring normal power")


def _log_events(lines) -> list[dict]:
    """The install log's hold evidence: `held=[...]` names (reason unknown) and
    `refused:` reasons."""
    out = []
    for line in lines or ():
        stamp = _STAMP.search(str(line))
        at = _parse_when(stamp.group("at")) if stamp else None
        m = _HELD_LINE.search(str(line))
        if m:
            for name in m.group("names").split(","):
                name = name.strip().strip("'\"")
                if "/" in name:
                    repo, file = name.split("/", 1)
                    out.append({"repo": repo, "file": file, "at": at,
                                "kind": "held", "reason": ""})
            continue
        m = _REFUSED_LINE.search(str(line))
        if m:
            repo, file = m.group("key").split("/", 1)
            out.append({"repo": repo, "file": file, "at": at,
                        "kind": "refused", "reason": m.group("why").strip()})
            continue
        # `auto-approved N, refused M: R/F.md: <error>` embeds the reason after
        # the key without a "dispatch refused" tag - keep it when the line is
        # a refusal summary.
        if "refus" in str(line).lower():
            m = _KEY_COLON.search(str(line))
            if m:
                repo, file = m.group("key").split("/", 1)
                out.append({"repo": repo, "file": file, "at": at,
                            "kind": "refused", "reason": m.group("why").strip()})
    return out


def _mode_events(lines, power_record) -> list[dict]:
    """[{at, mode}] - auto-detect gaming transitions in the log plus the current
    power.json record. Gaps before/between events are `normal`."""
    events = []
    for line in lines or ():
        stamp = _STAMP.search(str(line))
        at = _parse_when(stamp.group("at")) if stamp else None
        if at is None:
            continue
        if _GAMING.search(str(line)):
            events.append({"at": at, "mode": "gaming"})
        elif _NORMAL.search(str(line)):
            events.append({"at": at, "mode": "normal"})
    rec = power_record() if callable(power_record) else (power_record or {})
    if isinstance(rec, dict) and rec.get("mode"):
        at = None
        try:
            at = datetime.fromisoformat(str(rec["since"]))
        except (TypeError, ValueError):
            pass
        if at is not None:
            events.append({"at": at.replace(tzinfo=None), "mode": str(rec["mode"])})
    events.sort(key=lambda e: e["at"])
    return events


def _mode_hours(events, now: datetime, days: int) -> dict:
    """{mode: hours active in the window}. Unknown stretches count as normal."""
    horizon = now - timedelta(days=days)
    points = [e for e in events if e["at"] is not None]
    hours: dict[str, float] = {}
    mode, start = "normal", horizon
    for e in sorted(points, key=lambda e: e["at"]):
        at = e["at"].replace(tzinfo=None) if e["at"].tzinfo else e["at"]
        if at < horizon:
            mode = str(e["mode"])
            continue
        hours[mode] = hours.get(mode, 0.0) + (at - start).total_seconds() / 3600
        mode, start = str(e["mode"]), at
    if start < now:
        hours[mode] = hours.get(mode, 0.0) + (now - start).total_seconds() / 3600
    return hours


def _band_rows(scan_rows, queue_events, now) -> list[dict]:
    """Per band: directive count and median Approved -> In progress wait."""
    try:
        from directive_queue_mcp import priority
    except Exception:                                                       # noqa: BLE001
        return []
    waits: dict[str, list[float]] = {}
    counts: dict[str, int] = {}
    for d in scan_rows or ():
        try:
            b, _why = priority.band(d)
        except Exception:                                                   # noqa: BLE001
            continue
        counts[b] = counts.get(b, 0) + 1
    by_item: dict[str, list[dict]] = {}
    for e in queue_events:
        by_item.setdefault(caps_report._item(e), []).append(e)
    for band_name in list(counts):
        waits[band_name] = []
    for d in scan_rows or ():
        item = f"{getattr(d, 'repo', '')}/" \
               f"{getattr(getattr(d, 'path', None), 'name', '')}"
        try:
            b, _why = priority.band(d)
        except Exception:                                                   # noqa: BLE001
            continue
        approved_at = None
        for e in sorted(by_item.get(item, ()), key=lambda r: r["at"] or datetime.min):
            if e["new"] == "Approved":
                approved_at = e["at"]
            elif e["new"] == "In progress" and approved_at is not None and e["at"]:
                waits.setdefault(b, []).append(
                    max(0.0, (e["at"] - approved_at).total_seconds() / 3600))
                break
    return [{"band": b,
             "count": counts.get(b, 0),
             "median_wait_hours": (statistics.median(waits[b])
                                   if waits.get(b) else None)}
            for b in priority.BANDS]


def _capacity_facts(settings, seams) -> dict:
    """Measured resource facts keyed by `cap.guards` - the evidence a verdict
    cites. Each is {"at_limit": bool|None, "idle": bool|None, "fact": str}."""
    facts = {}
    try:
        from agentflow_loop import resource_sampler, resources
        lim = getattr(settings, "limits", None)
        free = resources.free_ram_gb()
        per = getattr(lim, "agent_ram_gb", None) or 3.0
        measured = ""
        try:
            recs = resource_sampler.read_records(
                resource_sampler.runs_path(getattr(settings, "state_dir", None)))
            peaks = [r.get("peak_mb") for r in recs
                     if isinstance(r.get("peak_mb"), (int, float))]
            p = resource_sampler.p90(peaks)
            if p:
                per = max(per, p / 1024)
                measured = f"measured p90 over {len(peaks)} samples, "
        except Exception:                                                   # noqa: BLE001
            pass
        slots = int(free // per)
        facts["ram"] = {"at_limit": slots <= 0, "idle": slots >= 2,
                        "fact": f"{free:g} GB free // {per:g} GB/agent ({measured}"
                                f"{slots} slot(s))"}
        ceiling = float(getattr(lim, "max_cpu_pct", 0) or 0)
        pct = resources.cpu_load_pct()
        facts["cpu"] = {"at_limit": bool(ceiling and pct >= ceiling),
                        "idle": bool(not ceiling or pct + 25 < ceiling),
                        "fact": f"sustained {pct:g}% (ceiling {ceiling:g}%)"}
    except Exception as exc:                                                # noqa: BLE001
        facts["ram"] = {"at_limit": None, "idle": None,
                        "fact": f"unmeasurable ({exc})"}
        facts["cpu"] = {"at_limit": None, "idle": None, "fact": "unmeasurable"}
    try:
        from agentflow_loop import spend
        picture = spend.current(settings, datetime.now().astimezone())
        row = spend.verdict(picture, "devin")
        minutes = row.get("minutes_today")
        ceilings = row.get("ceilings") or {}
        cap_m = ceilings.get("max_minutes_per_day")
        if cap_m:
            used = float(minutes or 0) / float(cap_m)
            facts["devin_usage"] = {
                "at_limit": used >= 0.95, "idle": used < 0.5,
                "fact": f"{minutes or 0:g}/{cap_m:g} Devin min today"}
        else:
            facts["devin_usage"] = {"at_limit": None, "idle": None,
                                    "fact": "no daily minute ceiling"}
        arow = spend.verdict(picture, "claude")
        share = arow.get("share")
        facts["claude_usage"] = {
            "at_limit": arow.get("ok") is False,
            "idle": (share is not None and share < 0.5),
            "fact": str(arow.get("reason") or "claude lane open")}
    except Exception:                                                       # noqa: BLE001
        facts.setdefault("devin_usage", {"at_limit": None, "idle": None,
                                         "fact": "budget unreadable"})
        facts.setdefault("claude_usage", {"at_limit": None, "idle": None,
                                          "fact": "budget unreadable"})
    return facts


def build(settings, days: int = 30, *, now: datetime | None = None,
          seams=None) -> dict:
    """The assembled report: verdicts per cap, mode hours, band stats."""
    now = (now or datetime.now()).replace(tzinfo=None)
    seams = seams or default_seams(settings)
    scan_rows = []
    try:
        scan_rows = list(seams.scan() or [])
    except Exception:                                                       # noqa: BLE001
        scan_rows = []
    queue_events = _queue_events(scan_rows)
    log_lines = []
    try:
        log_lines = seams.log_lines()
    except Exception:                                                       # noqa: BLE001
        pass
    ledger = _log_events(log_lines)
    try:
        for rec in seams.runs() or []:
            ledger.append({"repo": rec.get("repo"), "file": rec.get("file"),
                           "at": _parse_when(rec.get("started")),
                           "kind": "run", "reason": ""})
    except Exception:                                                       # noqa: BLE001
        pass
    try:
        for rec in seams.costs() or []:
            ledger.append({"repo": rec.get("repo"), "file": rec.get("file"),
                           "at": _parse_when(rec.get("ended")),
                           "kind": "death" if rec.get("outcome") in ("died", "killed")
                           else "outcome", "reason": str(rec.get("outcome") or "")})
    except Exception:                                                       # noqa: BLE001
        pass
    held_snapshot = []
    try:
        for row in (seams.levels() or {}).get("held") or []:
            key = str(row.get("key") or "")
            if "/" in key:
                repo, file = key.split("/", 1)
                held_snapshot.append(
                    {"repo": repo, "file": file, "at": now, "kind": "held",
                     "reason": "; ".join(row.get("reasons") or [])})
    except Exception:                                                       # noqa: BLE001
        pass
    ledger += held_snapshot
    caps = inventory(settings)
    facts = _capacity_facts(settings, seams)
    verdicts = []
    hold_map = {}
    unattributed = 0
    for cap in caps:
        h = caps_report.holds(cap, queue_events, ledger, days, now=now)
        hold_map[cap.name] = h
        verdicts.append(caps_report.assess(cap, h,
                                           capacity=facts.get(cap.guards) or {}))
    for row in ledger:
        if str(row.get("kind")) == "held" and not str(row.get("reason")):
            unattributed += 1
    mode_events = _mode_events(log_lines, seams.power_record)
    mode_hours = _mode_hours(mode_events, now, days)
    modes = [{"mode": c.name.split(":", 1)[1], "ceilings": str(c.value),
              "hours": round(mode_hours.get(c.name.split(":", 1)[1], 0.0), 1)}
             for c in caps if c.kind == "mode"]
    per_day, total_exits = caps_report.review_throughput(queue_events, days)
    return {"days": days, "generated": now, "caps": caps, "verdicts": verdicts,
            "modes": modes, "bands": _band_rows(scan_rows, queue_events, now),
            "holds": hold_map, "unattributed_holds": unattributed,
            "review_throughput": round(per_day, 2),
            "review_exits": total_exits}


def text(report: dict) -> str:
    """Three tables: caps (with verdicts), power modes (with active hours),
    priority bands (with per-band wait)."""
    lines = [f"# caps report - {report['days']}d window "
             f"(generated {report['generated']:%Y-%m-%d %H:%M})", "", "## caps"]
    header = (f"{'cap':<28} {'kind':<12} {'scope':<9} {'value':<38} {'source':<16} "
              f"{'holds':>5} {'med wait':>8}  verdict")
    lines += [header, "-" * len(header)]
    by_name = {v.cap: v for v in report["verdicts"]}
    for cap in report["caps"]:
        v = by_name.get(cap.name)
        wait = (f"{v.median_wait_minutes:.0f}m"
                if v and v.median_wait_minutes is not None else "-")
        value = str(cap.value)
        lines.append(f"{cap.name:<28} {cap.kind:<12} {cap.scope:<9} "
                     f"{value[:38]:<38} {cap.source:<16} "
                     f"{v.holds if v else 0:>5} {wait:>8}  "
                     f"{v.label if v else '-'}")
    with_holds = [v for v in report["verdicts"] if v.holds]
    if with_holds:
        lines += ["", "  shares: a hold's item then -> " +
                  " | ".join(f"{v.cap}: {v.pct_success:.0%} ok/"
                             f"{v.pct_death:.0%} died/{v.pct_nothing:.0%} nothing"
                             for v in with_holds)]
    if report.get("unattributed_holds"):
        lines.append(f"  ({report['unattributed_holds']} held events carry no "
                     "recorded reason - the tick logs names only)")
    lines += ["", "## power modes",
              f"{'mode':<10} {'active (window)':>15}  ceilings"]
    for row in report["modes"]:
        lines.append(f"{row['mode']:<10} {row['hours']:>13.1f}h  {row['ceilings']}")
    lines += ["", "## priority bands",
              f"{'band':<8} {'directives':>10} {'median wait':>12}"]
    for row in report["bands"]:
        wait = (f"{row['median_wait_hours']:.1f}h"
                if row["median_wait_hours"] is not None else "-")
        lines.append(f"{row['band']:<8} {row['count']:>10} {wait:>12}")
    lines += ["", f"review throughput: {report.get('review_throughput', 0):g} "
                  f"Reviews cleared/day ({report.get('review_exits', 0)} in window)"]
    return "\n".join(lines)


def daily_line(settings, now: datetime, *, days: int = 7, seams=None) -> str:
    """The daily report's one call: any cap labelled too-tight or
    holds-without-cause in the trailing `days`, plus review throughput."""
    rep = build(settings, days, now=now, seams=seams)
    flagged = [v.cap for v in rep["verdicts"]
               if v.label in ("too-tight", "holds-without-cause")]
    names = ", ".join(flagged) if flagged else "none"
    return (f"Caps ({days}d): {names} · reviews cleared "
            f"{rep['review_throughput']:g}/day")


def show(settings, args) -> int:
    """`agentflow caps show <name>` - one cap's row, then its hold history."""
    name = str(getattr(args, "name", "") or "")
    rep = build(settings, getattr(args, "days", 30))
    caps = {c.name: c for c in rep["caps"]}
    cap = caps.get(name) or caps.get(f"power:{name}") or caps.get(f"band:{name}")
    if cap is None:
        print(f"no cap named {name!r}; `agentflow caps report` lists them all")
        return 2
    v = {x.cap: x for x in rep["verdicts"]}.get(cap.name)
    print(f"{cap.name}  ({cap.kind} / {cap.scope} / {cap.source})")
    print(f"  value: {cap.value}")
    print(f"  path:  {cap.path}")
    if v is not None:
        wait = (f"{v.median_wait_minutes:.0f}m"
                if v.median_wait_minutes is not None else "-")
        print(f"  verdict: {v.label} - {v.holds} holds, median wait {wait}, "
              f"{v.pct_success:.0%} ok / {v.pct_death:.0%} died / "
              f"{v.pct_nothing:.0%} nothing" +
                  (f"  ({v.fact})" if v.fact else ""))
    for h in (rep.get("holds") or {}).get(cap.name, ()):
        rel = f"{h.released_at:%Y-%m-%d %H:%M}" if h.released_at else "waiting"
        wait = f"{h.wait_minutes:.0f}m" if h.wait_minutes is not None else "-"
        print(f"  {h.at:%Y-%m-%d %H:%M}  {h.item}  -> {rel} ({wait})  "
              f"{h.outcome}  {h.reason}")
    return 0


def main(settings, args) -> int:
    import json as _json
    rep = build(settings, getattr(args, "days", 30))
    if getattr(args, "json", False):
        def _ser(o):
            if isinstance(o, datetime):
                return o.isoformat()
            if hasattr(o, "__dataclass_fields__"):
                return {f: getattr(o, f) for f in o.__dataclass_fields__}
            return str(o)
        print(_json.dumps(rep, default=_ser, indent=1))
        return 0
    print(text(rep))
    return 0
