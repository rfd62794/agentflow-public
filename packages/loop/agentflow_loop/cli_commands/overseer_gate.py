"""`agentflow overseer-gate`: one digest-gated tick - the OS-scheduled driver
that runs the wake check and beat-digest with no model and starts the overseer
session only on a hit or the safety timer (roadmap P2)."""

from ._shared import load_settings

NAME = "overseer-gate"


def add_parser(sub) -> None:
    sub.add_parser("overseer-gate",
                   help="one digest-gated tick: runs `wake check` and "
                        "`beat-digest` with no model, and starts the overseer "
                        "session only on a hit or the safety timer "
                        "(inert unless [wake] gate_enabled)")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import digest_gate
    return digest_gate.main(settings)
