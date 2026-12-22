"""`agentflow power`: show or set this install's power mode."""

import sys

from agentflow_loop import autopilot, power

from ._shared import load_settings

NAME = "power"


def add_parser(sub) -> None:
    pw = sub.add_parser("power", help="show or set this install's power mode")
    # No choices=: [power.profiles.<name>] config entries are modes too, so the
    # name is checked post-parse against power.known_modes(settings).
    pw.add_argument("mode", nargs="?", metavar="MODE",
                    help="a built-in mode or a [power.profiles.<name>] entry "
                         "from this install's agentflow.toml")
    pw.add_argument("--for", dest="for_", metavar="DURATION",
                    help="expire after this long: 30m, 2h, 1h30m")
    pw.add_argument("--reason", default="", help="why the mode was set (stored in power.json)")
    pw.add_argument("--install", default=None, metavar="PEER",
                    help="send a signed power-request to this peer's mailbox agent name "
                         "(e.g. devin-overseer, claude-cleanroom-overseer) instead of setting "
                         "locally; needs --reason")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from datetime import datetime
    now = datetime.now().astimezone()
    if args.mode is not None and args.mode not in power.known_modes(settings):
        print(f"power: unknown power mode {args.mode!r}; use one of "
              f"{', '.join(power.known_modes(settings))}", file=sys.stderr)
        return 2
    if args.install:
        if not args.mode:
            print("power --install needs a mode", file=sys.stderr)
            return 2
        if not (args.reason or "").strip():
            print("power --install needs --reason (quote Robert's command)",
                  file=sys.stderr)
            return 2
        from agentflow_loop import power_remote
        try:
            result = power_remote.send_request(settings, args.install, args.mode,
                                               args.for_, args.reason, actor="cli")
        except power_remote.PowerRemoteError as exc:
            print(f"power: {exc}", file=sys.stderr)
            return 2
        print(f"power request sent to {args.install}: {result}")
        return 0
    if args.mode is not None:
        # The same authority rule the MCP `power` tool applies (power.may_set):
        # the actor is who this CLI runs as - AGENTFLOW_AGENT for an agent,
        # else the install's human actor (service.cli_actor covers both plus
        # the dispatched-run downgrade). The record names it via set_by_actor.
        from directive_queue_mcp import service as dq_service
        actor = dq_service.cli_actor()
        out = power.set_checked(settings, args.mode, args.for_, actor=actor,
                                set_by="cli", reason=args.reason, now=now)
        if "error" in out:
            print(f"power: {out['error']}", file=sys.stderr)
            return 2
    print(power.status_line(settings, now))
    # The effective picture: the overseer cadence and the limits the mode
    # actually produces. Under max `agents` is the live headroom count the
    # admission gate's slot probes would return right now.
    live = _live_agent_limit(settings, now)
    print(f"overseer beat: {power.beat_minutes(settings, now):g}m · "
          + power.limits_line(settings, now, live_agents=live))
    print(autopilot.status_line(now=now))
    return 0


def _live_agent_limit(settings, now) -> int | None:
    """The admission gate's effective agent count right now - only probed under
    `max`, where the readout should show the smart-adjusted headroom figure, not
    the HARD_MAX_AGENTS bound. Every other mode shows its ceiling instead, and a
    broken probe falls back to the ceiling too."""
    try:
        if power.current(settings, now) != "max":
            return None
        from directive_queue_mcp import admission
        return admission.effective_limit(settings, now, admission.default_seams())[0]
    except Exception:                                                    # noqa: BLE001
        return None
