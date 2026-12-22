"""`agentflow seat`: the one identity-and-roles surface for every overseer kind
(docs/superpowers/specs/2026-12-13-overseer-seats-framework.md section 3.5).

Phase 1: `join` (local), `whoami`, `lease claim|beat|release|show`, `release`.
Names live in agentflow_loop.seats, the cross-host role lease store (the relay branch) in
agentflow_loop.seat_leases. Exit codes: 0 ok, 1 usage/identity problem, 2 no relay branch
configured or unreachable, 3 a live holder already has the role."""

import sys
from contextlib import contextmanager

from ._shared import load_settings

NAME = "seat"


class _Unreachable(Exception):
    """The relay branch could not be opened, fetched or pushed (exit 2)."""

    def __init__(self, cause: BaseException):
        first = (str(cause).strip().splitlines() or [""])[0][:200]
        super().__init__(f"{type(cause).__name__}: {first}" if first else type(cause).__name__)


@contextmanager
def _relay():
    """Every relay-branch call runs inside this: a RelayError (fetch/push refused), an
    OSError (no git, a broken clone) or a subprocess error (git timed out) becomes
    _Unreachable, which dispatch turns into one line and exit 2 - never a traceback."""
    import subprocess
    from agentflow_loop import mailbox_relay as mr
    try:
        yield
    except (mr.RelayError, OSError, subprocess.SubprocessError) as exc:
        raise _Unreachable(exc) from exc


def add_parser(sub) -> None:
    p = sub.add_parser("seat", help="overseer seats: `join` picks this slot's name, `whoami` "
                                    "shows it, `lease claim|beat|release|show` is the "
                                    "cross-host role lease on the relay branch, `release` "
                                    "leaves (docs/superpowers/specs/2026-12-13-overseer-"
                                    "seats-framework.md)")
    ssub = p.add_subparsers(dest="seat_cmd", required=True)

    jn = ssub.add_parser("join", help="choose this slot's seat name and record it locally "
                                      "(no keys, no network)")
    jn.add_argument("--kind", default="", help="agent kind: claude | devin | agy | grok | ...")
    jn.add_argument("--role", default="", help="lead | builder-<repo> | reviewer | ...")
    jn.add_argument("--seat", default="", help="the full name instead of --kind/--role")
    jn.add_argument("--n", type=int, default=0, help="slot number for a multi-slot role")
    jn.add_argument("--next", dest="next_slot", action="store_true",
                    help="use the next free local slot number")

    who = ssub.add_parser("whoami", help="this seat: name, install, kind, role, actors, "
                                         "how it was resolved")
    who.add_argument("--seat", default="")
    who.add_argument("--lease", action="store_true",
                     help="also read this seat's role lease from the relay branch")

    ls = ssub.add_parser("lease", help="cross-host role lease on the relay branch")
    ls.add_argument("action", choices=("claim", "beat", "release", "show"))
    ls.add_argument("role", nargs="?", default="",
                    help="lead | builder:<repo> | reviewer (default: this seat's role; "
                         "`show` with no role lists every lease)")
    ls.add_argument("--seat", default="")

    rl = ssub.add_parser("release", help="leave: release this seat's role lease and drop "
                                         "its local record (kept when the release is "
                                         "refused; dropped when the relay is unreachable)")
    rl.add_argument("--seat", default="")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    try:
        return _run(args, settings)
    except _Unreachable as exc:
        print(f"seat {args.seat_cmd}: relay branch unreachable ({exc})", file=sys.stderr)
        return 2
    except ValueError as exc:                    # seats.SeatError is a ValueError
        print(f"seat {args.seat_cmd}: {exc}", file=sys.stderr)
        return 1


def _identity(args, settings):
    from agentflow_loop import seats, session_identity as si
    client = si.derive().client
    return seats.resolve(settings.state_dir, str(getattr(settings, "name", "") or ""),
                         explicit=getattr(args, "seat", ""), client=client)


def _store():
    """The lease store, or None when no relay branch is configured. Opening a configured
    relay that fails raises _Unreachable."""
    from agentflow_loop import seat_leases
    try:
        return seat_leases.open_store()
    except Exception as exc:                                     # noqa: BLE001
        raise _Unreachable(exc) from exc


def _run(args, settings) -> int:
    cmd = args.seat_cmd
    if cmd == "join":
        return _join(args, settings)
    seat, source = _identity(args, settings)
    if cmd == "whoami":
        return _whoami(args, settings, seat, source)
    if cmd == "lease":
        return _lease(args, seat)
    return _release(settings, seat)


def _join(args, settings) -> int:
    from agentflow_loop import seats
    install = str(getattr(settings, "name", "") or "")
    if args.seat:
        seat = seats.parse_seat(args.seat)
        if seat.install != install:
            raise seats.SeatError(f"seat {seat.name} belongs to install {seat.install}, "
                                  f"not this install ({install})")
    else:
        if not (args.kind and args.role):
            raise seats.SeatError("join needs --kind and --role (or --seat)")
        n = args.n or (seats.next_free_n(settings.state_dir, install, args.kind, args.role)
                       if args.next_slot else 0)
        seat = seats.format_seat(install, args.kind, args.role, n)
    if seat.root:
        raise seats.SeatError("a root seat is the install itself; nothing to join")
    path = seats.write_record(settings.state_dir, seat)
    print(f"seat: {seat.name}")
    print(f"record: {path}")
    print(f"export AGENTFLOW_SEAT={seat.name}   # your shell, so later `seat` calls resolve it")
    print(f"lease role: {seats.role_key(seat)}  (agentflow seat lease claim)")
    return 0


def _actors(seat) -> str:
    try:
        from agentflow_loop.config import REPO_ROOT
        from directive_queue_mcp import identity
        return ", ".join(sorted(identity.actors(REPO_ROOT, seat.name)))
    except Exception:                                            # noqa: BLE001
        return ""


def _whoami(args, settings, seat, source) -> int:
    from agentflow_loop import seat_leases as sl, seats
    print(f"seat: {seat.name}")
    print(f"install: {seat.install}{'  (root seat: an existing install)' if seat.root else ''}")
    print(f"kind: {seat.kind or '-'}")
    print(f"role: {seat.role or '-'}")
    print(f"slot: {seat.n or '-'}")
    print(f"resolved from: {source}")
    print(f"actors: {_actors(seat) or '-'}")
    if seat.root:
        return 0
    key = seats.role_key(seat)
    print(f"lease role: {key}")
    if args.lease:
        with _relay():
            store = _store()
            rec = store.read(key) if store else None
            live = store.is_live(rec) if store and rec else False
        if store is None:
            print("lease: relay branch not available")
        elif rec is None or rec.get("state") != "held":
            print("lease: free")
        else:
            state = "live" if live else "STALE"
            print(f"lease: {sl.printable(rec.get('seat'))}  {state}  "
                  f"beat_at {sl.printable(rec.get('beat_at'))}")
    return 0


def _holder():
    from agentflow_loop import seat_leases, session_identity as si
    return seat_leases.holder_from(si.derive())


def _role_for(args, seat) -> str:
    from agentflow_loop import seats
    if args.role:
        return args.role
    if seat.root:
        raise seats.SeatError("this is a root seat with no role; pass the role to lease, "
                              "e.g. `seat lease claim lead`, or `seat join` first")
    return seats.role_key(seat)


def _lease(args, seat) -> int:
    with _relay():
        return _lease_io(args, seat)


def _lease_io(args, seat) -> int:
    from agentflow_loop import seat_leases as sl
    store = _store()
    if store is None:
        print("seat lease: no relay branch configured or reachable ([mailbox] relay)",
              file=sys.stderr)
        return 2
    if args.action == "show":
        rows = [store.read(args.role)] if args.role else store.list()
        rows = [r for r in rows if r]
        p = sl.printable                    # relay records are untrusted terminal text
        for r in rows:
            h = r.get("holder") if isinstance(r.get("holder"), dict) else {}
            state = r.get("state") if r.get("state") != "held" else \
                ("live" if store.is_live(r) else "STALE")
            print(f"{p(r.get('role'))}  {p(r.get('seat'))}  {p(state)}  "
                  f"beat_at {p(r.get('beat_at'))}  ttl {sl.ttl_text(r.get('ttl_s'))}  "
                  f"{p(h.get('label') or '?')} on {p(h.get('host') or '?')}")
        if not rows:
            print("no role leases recorded" if not args.role else f"{args.role}: free")
        return 0
    role = _role_for(args, seat)
    holder = _holder()
    if args.action == "release":
        res = store.release(role, seat.name, holder)
        print(f"{role}: {res.status}")
        return 3 if res.status == "refused" else 0
    res = store.acquire(role, seat.name, holder)
    if res.status == "refused":
        line = sl.second_holder_line(role, seat.name, res.lease)
        if args.action == "claim" or sl.hard_stop():
            print(f"REFUSED {line}", file=sys.stderr)
            return 3
        print(f"WARNING second holder: {line} (warn-only until "
              "seat_leases.SECOND_HOLDER_HARD_STOP flips)", file=sys.stderr)
        return 0
    print(f"{role}: {res.status} by {seat.name} (beat_at {res.lease['beat_at']}, "
          f"ttl {sl.ttl_text(res.lease['ttl_s'])})")
    if res.status == "takeover":
        prev = res.previous or {}
        print(f"took over from {sl.printable(prev.get('seat'))} "
              f"(last beat {sl.printable(prev.get('beat_at'))})")
    return 0


def _release(settings, seat) -> int:
    """Release the role lease, then drop the local record. A REFUSED release (another live
    holder) keeps the record and exits 3; an unreachable relay still drops it (the lease goes
    stale by its ttl) and exits 2."""
    from agentflow_loop import seats
    rc = 0
    if not seat.root:
        key = seats.role_key(seat)
        try:
            with _relay():
                store = _store()
                res = store.release(key, seat.name, _holder()) if store is not None else None
        except _Unreachable as exc:
            print(f"seat release: relay branch unreachable ({exc}); lease {key} left to go "
                  "stale, local seat record dropped", file=sys.stderr)
            res, rc = None, 2
        if res is not None:
            print(f"{key}: {res.status}")
            if res.status == "refused":
                print(f"seat release: {key} is held by another live session; local seat "
                      "record kept", file=sys.stderr)
                return 3
        try:
            import shutil
            shutil.rmtree(seats.seat_dir(settings.state_dir, seat.name), ignore_errors=True)
        except ValueError:
            pass
    else:
        print("root seat: nothing to release")
    return rc
