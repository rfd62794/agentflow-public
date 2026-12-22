"""Cloud cost, part 3: the daily rollup (busy, billed, idle), the idle-by-default projection
and the text table (docs/CLOUD_COST.md)."""

from __future__ import annotations

from collections import Counter
from datetime import UTC, date, datetime, timedelta, tzinfo

from agentflow_loop.cloud_cost import (
    CostError,
    _iso,
    day_bounds,
    local_day,
    parse_time,
    vm_hourly,
)
from agentflow_loop.cost_per_work import ET

# ---- the daily rollup ---------------------------------------------------------------------

def parse_windows(specs: list[str]) -> list[tuple[datetime, datetime | None]]:
    """VM on-windows from "START" (still on) or "START..END" (ISO; no zone = UTC)."""
    out = []
    for spec in specs or []:
        a, _, b = str(spec).partition("..")
        start, end = parse_time(a), parse_time(b) if b else None
        if start is None or (b and end is None) or (end and end <= start):
            raise CostError(f"cannot read the VM window {spec!r} (START or START..END, ISO)")
        out.append((start, end))
    return out


def on_hours(windows, start: datetime, end: datetime, through: datetime) -> float:
    """Hours of [start, end) the VM was on, counting no time after `through`."""
    total = 0.0
    for w0, w1 in windows:
        lo, hi = max(w0, start), min(w1 or through, end, through)
        if hi > lo:
            total += (hi - lo).total_seconds() / 3600
    return total


def _in_window(windows, when: datetime | None) -> bool:
    return when is not None and any(w0 <= when < (w1 or datetime.max.replace(tzinfo=UTC))
                                    for w0, w1 in windows)


def _days(first: str, last: str) -> list[str]:
    d, end, out = date.fromisoformat(first), date.fromisoformat(last), []
    while d <= end:
        out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def rollup(records: list[dict], prices: dict, *, windows=(), vm_machine: str = "e2-standard-8",
           vm_provisioning: str = "on_demand", disk_gb: float = 0.0, through: datetime,
           merged: list[dict] | None = None, tz: tzinfo = ET) -> dict:
    """Per local day: runs, minutes, busy cost, billed cost (idle VM hours while a window
    says the VM was on, and its disk for every hour from the first window's start through
    `through`: a disk bills while the VM exists, stopped or not), idle, cost per run and per
    merged PR; the totals; and each run's attributed cost (its own plus a share of the day's
    idle VM). With no window the VM counts only while runs were going and no disk."""
    windows = list(windows)
    hourly, hourly_key = vm_hourly(prices, vm_machine, vm_provisioning)
    if windows and hourly is None:
        raise CostError(f"VM windows given but {hourly_key}")
    disk_hour = disk_gb * float(prices["pd_balanced_gb_month"]) / float(prices["hours_per_month"])
    warnings = []
    if not windows and any(r["source"] == "vm" for r in records):
        warnings.append("no --vm-on window given: the VM is taken as on only while its runs "
                        "were going (billed = busy) and its disk is not counted; give --vm-on "
                        "START[..END] for a VM that stays on")
    # The disk exists from the VM's first switch-on and bills until `through`, stopped or not.
    disk_from = [(min(w0 for w0, _ in windows), None)] if windows and disk_gb else []
    days = {r["day"] for r in records}
    for w0, w1 in windows:
        if w0 <= through:
            days |= {local_day(w0, tz), local_day(min(w1 or through, through), tz)}
    if disk_from and disk_from[0][0] <= through:
        days.add(local_day(through, tz))
    merged = merged or []
    merged_by_day = Counter(m["day"] for m in merged)
    out_days, attributed = [], []
    for day in _days(min(days), max(days)) if days else []:
        start, end = day_bounds(day, tz)
        runs = [r for r in records if r["day"] == day]
        priced = [r for r in runs if r.get("usd_est") is not None]
        busy = sum(r["usd_est"] for r in priced)
        build = sum(r["usd_est"] for r in priced if r["source"] == "cloud_build")
        vm_runs = [r for r in runs if r["source"] == "vm"]
        inside = [r for r in vm_runs if _in_window(
            windows, parse_time(r.get("started_at")) or parse_time(r.get("finished_at")))
            or (not r.get("started_at") and not r.get("finished_at")
                and on_hours(windows, start, end, through) > 0)]
        outside = [r for r in vm_runs if r not in inside]
        for r in outside:
            if windows:
                warnings.append(f"{r['run_id']} ({day}) ran outside every VM window: its own "
                                "cost is counted as billed")
        hours = on_hours(windows, start, end, through)
        disk_usd = on_hours(disk_from, start, end, through) * disk_hour
        vm_billed = hours * (hourly or 0.0) + disk_usd
        busy_inside = sum(r["usd_est"] for r in inside if r.get("usd_est") is not None)
        billed = build + vm_billed + sum(r["usd_est"] for r in outside
                                         if r.get("usd_est") is not None)
        idle_vm = max(0.0, vm_billed - busy_inside)
        if vm_billed and busy_inside > vm_billed + 1e-9:
            warnings.append(f"{day}: VM runs' own cost is above the hours the VM was on "
                            "(overlapping runs?); idle reads 0")
        share = idle_vm / len(inside) if inside else 0.0
        for r in runs:
            own = r.get("usd_est")
            extra = share if r in inside else 0.0
            attributed.append({"run_id": r["run_id"], "day": day, "source": r["source"],
                               "usd_est": own, "idle_share": round(extra, 6),
                               "attributed_usd": (round((own or 0.0) + extra, 6)
                                                  if own is not None or extra else None)})
        idle = max(0.0, billed - busy)
        n_merged = merged_by_day.get(day, 0)
        known = billed > 0 or len(priced) == len(runs)   # 0 billed with unpriced runs: unknown
        out_days.append({
            "day": day, "runs": len(runs), "runs_priced": len(priced),
            "runs_vm": len(vm_runs), "runs_cloud_build": len(runs) - len(vm_runs),
            "outcomes": dict(Counter(r["outcome"] for r in runs)),
            "wall_minutes": round(sum(r["wall_minutes"] for r in runs
                                      if r.get("wall_minutes") is not None), 1),
            "billed_minutes": round(sum(r["billed_minutes"] for r in runs
                                        if r.get("billed_minutes") is not None), 1),
            "busy_usd": round(busy, 4), "vm_on_hours": round(hours, 2),
            "vm_billed_usd": round(vm_billed, 4), "disk_usd": round(disk_usd, 4),
            "cloud_build_usd": round(build, 4),
            "billed_usd": round(billed, 4), "idle_usd": round(idle, 4),
            "idle_fraction": round(idle / billed, 3) if billed else None,
            "usd_per_run": round(billed / len(runs), 4) if runs and known else None,
            "busy_usd_per_run": round(busy / len(priced), 4) if priced else None,
            "merged_prs": n_merged,
            "usd_per_merged_pr": round(billed / n_merged, 4) if n_merged and known else None})
    tot_runs = sum(d["runs"] for d in out_days)
    tot_priced = sum(d["runs_priced"] for d in out_days)
    tot_billed = sum(d["billed_usd"] for d in out_days)
    tot_busy = sum(d["busy_usd"] for d in out_days)
    tot_merged = sum(d["merged_prs"] for d in out_days)
    totals = {"runs": tot_runs, "runs_priced": tot_priced,
              "outcomes": dict(sum((Counter(d["outcomes"]) for d in out_days), Counter())),
              "wall_minutes": round(sum(d["wall_minutes"] for d in out_days), 1),
              "billed_minutes": round(sum(d["billed_minutes"] for d in out_days), 1),
              "busy_usd": round(tot_busy, 4),
              "vm_on_hours": round(sum(d["vm_on_hours"] for d in out_days), 2),
              "vm_billed_usd": round(sum(d["vm_billed_usd"] for d in out_days), 4),
              "disk_usd": round(sum(d["disk_usd"] for d in out_days), 4),
              "cloud_build_usd": round(sum(d["cloud_build_usd"] for d in out_days), 4),
              "billed_usd": round(tot_billed, 4),
              "idle_usd": round(max(0.0, tot_billed - tot_busy), 4),
              "idle_fraction": (round(max(0.0, tot_billed - tot_busy) / tot_billed, 3)
                                if tot_billed else None),
              "usd_per_run": round(tot_billed / tot_runs, 4) if tot_runs else None,
              "busy_usd_per_run": round(tot_busy / tot_priced, 4) if tot_priced else None,
              "merged_prs": tot_merged,
              "usd_per_merged_pr": round(tot_billed / tot_merged, 4) if tot_merged else None}
    return {"basis": {"prices_as_of": prices.get("as_of"), "currency": prices.get("currency"),
                      "region": prices.get("region"), "vm_machine": vm_machine,
                      "vm_provisioning": vm_provisioning, "vm_hourly_usd": hourly,
                      "vm_hourly_key": hourly_key if hourly is not None else None,
                      "disk_gb": disk_gb,
                      "pd_balanced_gb_month": prices.get("pd_balanced_gb_month"),
                      "cloud_build_minute": prices.get("cloud_build_minute"),
                      "vm_windows": [[_iso(a), _iso(b)] for a, b in windows],
                      "through": _iso(through), "timezone": str(tz),
                      "merged_pr_source_rows": len(merged)},
            "days": out_days, "totals": totals, "runs": attributed,
            "warnings": list(dict.fromkeys(warnings))}


def _merge(spans: list[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    out: list[list[datetime]] = []
    for a, b in sorted(spans):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [(a, b) for a, b in out]


def idle_by_default(records: list[dict], prices: dict, *, through: datetime, days: int = 3,
                    idle_minutes: float = 20.0, vm_machine: str = "e2-standard-8",
                    vm_provisioning: str = "spot", disk_gb: float = 100.0,
                    tz: tzinfo = ET) -> dict:
    """What the last `days` local days (ending on the day of `through`) would have cost with
    the VM idle by default: on only from each VM run's start until `idle_minutes` after it
    ends (overlapping spans merged), at the `vm_provisioning` hourly price, plus the boot
    disk, which bills all day whether the VM runs or not, plus the Cloud Build runs' own
    cost. A VM run with no times counts its wall minutes plus the idle tail."""
    hourly, key = vm_hourly(prices, vm_machine, vm_provisioning)
    if hourly is None:
        raise CostError(key)
    disk_day = disk_gb * float(prices["pd_balanced_gb_month"]) \
        / float(prices["hours_per_month"]) * 24
    tail = timedelta(minutes=idle_minutes)
    last = date.fromisoformat(local_day(through, tz))
    out_days = []
    for n in range(days - 1, -1, -1):
        day = (last - timedelta(days=n)).isoformat()
        start, end = day_bounds(day, tz)
        runs = [r for r in records if r["day"] == day]
        spans, loose = [], 0.0
        for r in runs:
            if r["source"] != "vm":
                continue
            s0, f0 = parse_time(r.get("started_at")), parse_time(r.get("finished_at"))
            wall = r.get("wall_minutes")
            if s0 is None and f0 is not None and wall is not None:
                s0 = f0 - timedelta(minutes=wall)
            if f0 is None and s0 is not None and wall is not None:
                f0 = s0 + timedelta(minutes=wall)
            if s0 is not None and f0 is not None:
                spans.append((s0, f0 + tail))
            elif wall is not None:
                loose += (wall + idle_minutes) / 60
        hours = loose + sum((min(b, end) - max(a, start)).total_seconds() / 3600
                            for a, b in _merge(spans) if min(b, end) > max(a, start))
        build = sum(r["usd_est"] for r in runs
                    if r["source"] == "cloud_build" and r.get("usd_est") is not None)
        vm_usd = hours * hourly
        out_days.append({"day": day, "vm_runs": sum(r["source"] == "vm" for r in runs),
                         "vm_on_hours": round(hours, 2), "vm_usd": round(vm_usd, 4),
                         "disk_usd": round(disk_day, 4), "cloud_build_usd": round(build, 4),
                         "total_usd": round(vm_usd + disk_day + build, 4)})
    total = sum(d["total_usd"] for d in out_days)
    return {"basis": {"days": days, "through": _iso(through), "idle_minutes": idle_minutes,
                      "vm_machine": vm_machine, "vm_provisioning": vm_provisioning,
                      "vm_hourly_usd": hourly, "vm_hourly_key": key, "disk_gb": disk_gb,
                      "disk_usd_per_day": round(disk_day, 4)},
            "days": out_days, "total_usd": round(total, 4),
            "usd_per_day": round(total / days, 4) if days else None}


def render_idle_by_default(proj: dict) -> str:
    b = proj["basis"]
    lines = ["", (f"Idle by default (projection): the VM on only for each run plus "
                  f"{b['idle_minutes']:g} idle minutes, {b['vm_machine']} {b['vm_provisioning']} "
                  f"{b['vm_hourly_usd']}/h, plus a {b['disk_gb']:g} GB pd-balanced boot disk all "
                  f"day ({b['disk_usd_per_day']:.2f}/day), plus Cloud Build; last {b['days']} "
                  f"days through {b['through']}."),
             (f"{'day':<10} {'vm_runs':>7} {'vm_on_h':>7} {'vm$':>6} {'disk$':>6} "
              f"{'build$':>6} {'total$':>7}")]
    for d in proj["days"]:
        lines.append(f"{d['day']:<10} {d['vm_runs']:>7} {d['vm_on_hours']:>7.2f} "
                     f"{d['vm_usd']:>6.2f} {d['disk_usd']:>6.2f} {d['cloud_build_usd']:>6.2f} "
                     f"{d['total_usd']:>7.2f}")
    lines.append(f"Idle-by-default daily cost: {_money(proj['usd_per_day'])} a day "
                 f"({_money(proj['total_usd'])} over {b['days']} days).")
    return "\n".join(lines)


HEADER = ("Google Cloud test-run cost: LIST-PRICE ESTIMATES from run records, not the "
          "billing export.")


def _money(v) -> str:
    return "-" if v is None else f"{v:.2f}"


def render(result: dict, notes: list[str] | None = None) -> str:
    b, t = result["basis"], result["totals"]
    windows = ", ".join(f"{a}..{z or 'still on'}" for a, z in b["vm_windows"]) or "none given"
    hourly = "unpriced" if b["vm_hourly_usd"] is None else b["vm_hourly_usd"]
    prices = (f"Prices: infra/mini-harness/prices.json as of {b['prices_as_of']} "
              f"({b['region']}, {b['currency']}). VM {b['vm_machine']} "
              f"{b['vm_provisioning']} {hourly}/h, disk {b['disk_gb']:g} GB pd-balanced at "
              f"{b['pd_balanced_gb_month']}/GB-month, Cloud Build {b['cloud_build_minute']}/min.")
    window = (f"VM on: {windows} (counted through {b['through']}). Days are "
              f"{b['timezone']} calendar days.")
    legend = ("busy = the runs' own minutes at list price; billed = Cloud Build minutes plus "
              "every hour the VM was on, plus its disk from the first VM-on start (a disk "
              "bills while the VM is stopped); idle = billed - busy.")
    columns = (f"{'day':<10} {'runs':>4} {'wall_min':>8} {'busy$':>7} {'vm_on_h':>7} "
               f"{'billed$':>8} {'idle$':>7} {'idle%':>5} {'$/run':>6} {'merged':>6} "
               f"{'$/merged_pr':>11}")
    lines = [HEADER, prices, window, legend, *[f"Note: {n}" for n in notes or []], "",
             columns]

    def row(label, d):
        pct = "-" if d["idle_fraction"] is None else f"{d['idle_fraction'] * 100:.0f}"
        return (f"{label:<10} {d['runs']:>4} {d['wall_minutes']:>8.1f} {d['busy_usd']:>7.2f} "
                f"{d['vm_on_hours']:>7.1f} {d['billed_usd']:>8.2f} {d['idle_usd']:>7.2f} "
                f"{pct:>5} {_money(d['usd_per_run']):>6} {d['merged_prs']:>6} "
                f"{_money(d['usd_per_merged_pr']):>11}")

    lines += [row(d["day"], d) for d in result["days"]]
    lines.append(row("total", t))
    outcomes = ", ".join(f"{k}={v}" for k, v in sorted(t["outcomes"].items()))
    unpriced = t["runs"] - t["runs_priced"]
    summary = (f"Busy cost per priced run: {_money(t['busy_usd_per_run'])}; billed cost per "
               f"run: {_money(t['usd_per_run'])}; VM billed {_money(t['vm_billed_usd'])} over "
               f"{t['vm_on_hours']:.1f} h on, Cloud Build {_money(t['cloud_build_usd'])}.")
    lines += ["", (f"Outcomes: {outcomes}. Runs with no price (no minutes or machine "
                   f"known): {unpriced}."), summary]
    lines += [f"WARN {w}" for w in result["warnings"]]
    return "\n".join(lines)
