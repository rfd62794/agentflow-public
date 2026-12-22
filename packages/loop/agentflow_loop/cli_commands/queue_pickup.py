"""`agentflow queue-pickup`: which gate holds every row that is not moving
(Queue_Pickup_Janitor WP2). Report-only: writes
<state_dir>/janitor/queue_pickup/report.{json,md} and prints a summary."""

from ._shared import load_settings

NAME = "queue-pickup"


def add_parser(sub) -> None:
    qp = sub.add_parser("queue-pickup", help="report every stalled queue row and the gate "
                        "holding it (report-only; writes janitor/queue_pickup/report.*)")
    qp.add_argument("--json", action="store_true", help="print the report as JSON")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import janitor_queue_pickup
    report = janitor_queue_pickup.build(settings)
    if args.json:
        import json as _json
        print(_json.dumps(report, default=str))
        return 0
    print(janitor_queue_pickup.summary_line(report))
    for f in report["findings"]:
        print(f"  {f['detector']}: {f['repo']}:{f['file']} - {f['reason']}")
    if report.get("path"):
        print(f"  report: {report['path']}")
    if report.get("write_error"):
        print(f"  report not written: {report['write_error']}")
    return 0
