"""`agentflow hardware`: the hardware-health readings - board thermal zones
(never the CPU package), CPU performance vs load, physical-disk health, volume
free space and the 7-day event counts. `--sample` takes one reading now and
appends it to the hardware-health ledger; plain `hardware` shows the latest."""

import json
from datetime import datetime

from ._shared import load_settings

NAME = "hardware"


def add_parser(sub) -> None:
    p = sub.add_parser("hardware",
                       help="latest hardware-health readings and findings")
    p.add_argument("--json", action="store_true",
                   help="print the latest row and findings as JSON")
    p.add_argument("--sample", action="store_true",
                   help="take one reading now and append it to the "
                        "hardware-health ledger")
    cmds = p.add_subparsers(dest="hardware_cmd")   # never "cmd": that is the
                                                   # top-level router's dest
    hist = cmds.add_parser(
        "history", help="per-day trend from the hardware-health ledger")
    hist.add_argument("--days", type=int, default=7,
                      help="days of history to show (default 7)")


def _events_line(row: dict) -> str:
    from agentflow_loop import hardware_health as hh
    events = row.get("events_7d")
    if not isinstance(events, dict):
        return "events last 7d: unknown"
    unexp = row.get("unexpected_or_power_cut_7d")
    whea, diskerr = hh._error_events(events)
    kpp = sum(v for k, v in events.items()
              if k.startswith("Microsoft-Windows-Kernel-Processor-Power/"))
    parts = [f"unexpected-or-power-cut {unexp if unexp is not None else 'unknown'}",
             f"whea {whea if whea is not None else 'unknown'}",
             f"disk-errors {diskerr if diskerr is not None else 'unknown'}",
             f"firmware-throttle-notices {kpp}"]
    return "events last 7d: " + " · ".join(parts)


def render(row: dict, findings: list) -> str:
    """The text view: the readings first (each or "unknown"), then findings."""
    from agentflow_loop import hardware_health as hh
    row = row if isinstance(row, dict) else {}
    lines = ["hardware health:"]
    zones = row.get("zones_c")
    if zones:
        temps = ", ".join(f"{n} {v}C" for n, v in sorted(zones.items()))
        lines.append(f"  thermal zones: {temps}  "
                     "(board zones - not necessarily the CPU package)")
    else:
        lines.append("  thermal zones: unknown")
    perf, load = row.get("cpu_perf_pct"), row.get("cpu_load_pct")
    cpu = [f"performance {perf:g}%" if perf is not None
           else "performance unknown",
           f"load {load:g}%" if load is not None else "load unknown"]
    lines.append("  cpu: " + ", ".join(cpu))
    disks = row.get("disks")
    if not disks:
        lines.append("  disks: unknown" if disks is None else "  disks: none")
    else:
        for d in disks:
            size = (f", {d['size_gb']:g} GB"
                    if isinstance(d.get("size_gb"), (int, float)) else "")
            media = f", {d['media']}" if d.get("media") else ""
            lines.append(f"  disk {d.get('name') or '?'}: "
                         f"{d.get('health') or 'unknown'}"
                         f" ({d.get('operational') or 'unknown'}"
                         f"{media}{size})")
    volumes = row.get("volumes")
    if not volumes:
        lines.append("  volumes: unknown" if volumes is None
                     else "  volumes: none")
    else:
        for v in volumes:
            free = (f"{v['free_gb']:g} GB free"
                    if isinstance(v.get("free_gb"), (int, float))
                    else "free unknown")
            lines.append(f"  volume {v.get('drive') or '?'}: {free}")
    fans = row.get("fans")
    lines.append(f"  fans: {fans if fans is not None else 'unknown'}")
    uptime = hh._float(row.get("uptime_h"))
    boot = row.get("last_boot")
    lines.append("  uptime: " +
                 (f"{uptime:g} h" + (f" (last boot {boot})" if boot else "")
                  if uptime is not None else
                  ("unknown" + (f" (last boot {boot})" if boot else ""))))
    lines.append("  " + _events_line(row))
    lines.append("findings:")
    for f in findings or []:
        lines.append(f"  {f['severity']:>4} {f['id']}: {f['message']}")
    if not findings:
        lines.append("  none")
    return "\n".join(lines)


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    if getattr(args, "hardware_cmd", None) == "history":
        from agentflow_loop import hardware_alerts
        lines = hardware_alerts.history_lines(
            settings, days=getattr(args, "days", 7) or 7)
        if not lines:
            print("hardware: no readings in the window - "
                  "`agentflow hardware --sample` takes one now")
        else:
            print("\n".join(lines))
        return 0
    from agentflow_loop import hardware_health
    if args.sample:
        from agentflow_loop import hardware_health_io
        row = hardware_health.record(settings, hardware_health_io.default_seams(),
                                     datetime.now().astimezone())
    else:
        row = hardware_health.latest(settings)
        if row is None:
            print("hardware: no reading yet - `agentflow hardware --sample` "
                  "takes one now")
            return 0
    findings = hardware_health.assess(row, hardware_health.thresholds(settings))
    if args.json:
        print(json.dumps({"row": row, "findings": findings}))
    else:
        print(render(row, findings))
    return 0
