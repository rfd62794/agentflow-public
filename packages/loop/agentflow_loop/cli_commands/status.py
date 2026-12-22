"""`agentflow status`: summarise the digest."""

from ._shared import load_settings

NAME = "status"


def add_parser(sub) -> None:
    sub.add_parser("status", help="summarise the digest")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    try:
        lines = [l for l in settings.digest.read_text(encoding="utf-8").splitlines() if l.startswith("- ")]
    except OSError:
        lines = []
    print("\n".join(lines[:20]) or "digest is empty")
    # The live fleet by lane ("claude-laptop · haiku") — the same runs the
    # swarm document and `agentflow watch` read (Claude_Model_Lanes §3.5).
    try:
        from agentflow_loop import oversight
        items = (oversight.runs(settings).get("runs") or {}).get("items") or []
    except Exception:                                             # noqa: BLE001
        items = []
    if items:
        shown = ", ".join(
            f"{r.get('agent') or '?'}"
            + (f" · {r['lane']}" if r.get("lane") else "")
            + f" {r.get('repo')}/{r.get('file')}" for r in items)
        print(f"running: {shown}")
    cap = _capacity_lines(settings)
    if cap:
        print(cap)
    try:
        from agentflow_loop import employees, front_door
        rows = employees.status_rows(settings.state_dir, front_door.default_pid_alive)
        for line in employees.render_rows(rows):
            print(line)
    except Exception:                                                    # noqa: BLE001
        pass
    return 0


def _capacity_lines(settings) -> str:
    """One headroom line per install for `agentflow status` - this install's live
    capacity block first, then each peer's last known status document. The lines
    come from the published capacity blocks, not fresh probes on the peers.
    Best-effort: a failed read prints nothing rather than breaking `status`."""
    try:
        from datetime import datetime
        from agentflow_loop import collective, peers
        now = datetime.now()
        docs = [collective.build(settings, now)]
        docs += [entry.get("doc") for entry in peers.cached(settings, now)]
        return "\n".join(l for l in
                         (peers.capacity_line(d, now) for d in docs) if l)
    except Exception:                                                    # noqa: BLE001
        return ""
