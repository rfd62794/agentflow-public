"""`agentflow overseer sessions`: who currently holds each actor's session lease
(agentflow_loop.session_identity), with duplicate sessions flagged. `--touch --as
<actor>` stamps the caller's session onto that actor's lease without sending mail - the
beat's heartbeat step - and exits 3 (and warns on stderr) when another live session
already holds it."""

import os
import sys


def add_parser(ovsub) -> None:
    p = ovsub.add_parser("sessions", help="live session-lease holders per mail actor; "
                                          "flags an actor spoken for by two sessions")
    p.add_argument("--touch", action="store_true",
                   help="stamp this session on --as's lease (a beat heartbeat); exit 3 "
                        "when another live session holds it")
    p.add_argument("--as", dest="as_", default=None,
                   help="the actor to touch (default: env AGENTFLOW_AGENT)")
    p.add_argument("--no-leases", action="store_true",
                   help="skip the cross-host role leases (a relay-branch read)")


def dispatch(args, settings) -> int:
    from agentflow_loop import session_identity as si
    me = si.derive()
    state_dir = settings.state_dir
    rc = 0
    if args.touch:
        actor = args.as_ or os.environ.get("AGENTFLOW_AGENT") or ""
        if not actor:
            print("overseer sessions: --touch needs --as <actor> (or AGENTFLOW_AGENT)",
                  file=sys.stderr)
            return 1
        verdict = si.check(state_dir, actor, me)
        print(f"{actor}: {verdict.status} ({me.label})")
        if verdict.second:
            print(si.warning_for(actor, me, verdict), file=sys.stderr)
            rc = 3
    print(f"this session: {me.label}")
    rows = si.leases_overview(state_dir)
    for r in rows:
        h = r["holder"]
        state = "STALE" if r["stale"] else "live"
        line = f"{r['actor']}  holder={h.get('label', '?')}  {state}  last stamp " \
               f"{int(r['age_s'] // 60)}m ago"
        if r["duplicate"]:
            line += f"  DUPLICATE: 2nd session {r['challenger'].get('label', '?')}"
        print(line)
    if not rows:
        print("no session leases recorded yet")
    if not getattr(args, "no_leases", False):
        _print_role_leases()
    return rc


def _print_role_leases() -> None:
    """Cross-host role leases from the relay branch (agentflow seat lease), appended as
    `role ...` lines after the local view (an addition: the local lines and the exit code
    are unchanged). Prints nothing when no relay is configured; when the relay is
    unreachable, one `role leases unavailable` line on stderr and no partial output.
    `--no-leases` skips the relay fetch entirely."""
    try:
        from agentflow_loop import seat_leases
        store = seat_leases.open_store()
        p = seat_leases.printable                   # relay text is untrusted: escape it
        lines = []
        for r in (store.list() if store else []):
            h = r["holder"]                         # list() returns sanitized records
            state = r["state"] if r["state"] != "held" else \
                ("live" if store.is_live(r) else "STALE")
            lines.append(f"role {p(r['role'])}  seat={p(r['seat'])}  {p(state)}  "
                         f"holder={p(h['label'] or '?')} on {p(h['host'] or '?')}  "
                         f"beat_at {p(r['beat_at'])}")
    except Exception as exc:                                     # noqa: BLE001
        print(f"role leases unavailable ({type(exc).__name__})", file=sys.stderr)
        return
    for line in lines:
        print(line)
