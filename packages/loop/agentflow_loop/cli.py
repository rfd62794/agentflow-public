"""The agentflow command - a COMMANDS table of cli_commands modules; each
module owns one verb's parser registration and dispatch."""

from __future__ import annotations

import argparse
import sys

from agentflow_core import hidden_children

from agentflow_loop import cli_registry

# verb -> module path (`module` or `module:ATTR`); only the selected verb's module is
# imported. Registration order IS the `agentflow --help` verb order.
COMMANDS: dict[str, str] = {verb: target for verb, (target, _help) in cli_registry.VERBS.items()}


def __getattr__(name: str):
    """Helpers re-exported for tests that reach them through cli.* (they live with their
    only real caller's command module); resolved on first use so cli import stays light."""
    if name == "_identity_step2":
        from agentflow_loop.cli_commands.identity import _identity_step2
        return _identity_step2
    if name == "_identity_token":
        from agentflow_loop.cli_commands.identity_token import _identity_token
        return _identity_token
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _console_safe(streams=None) -> None:
    """Never crash on a character the console cannot show. A Windows console on cp1252 raised
    UnicodeEncodeError on the queue's own '→' (`agentflow decisions`, laptop 2026-09-24); a
    stream that is not UTF-8 now replaces what it cannot encode instead."""
    for stream in streams if streams is not None else (sys.stdout, sys.stderr):
        encoding = (getattr(stream, "encoding", "") or "").lower().replace("-", "")
        if encoding in ("utf8", "utf8sig"):
            continue
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError, OSError):
            pass                        # not a reconfigurable text stream (a test capture): leave it


def _full_parser() -> argparse.ArgumentParser:
    """The whole verb list from the static table: names and help, no verb module imported.
    Used for --help, a missing/unknown verb, and error text."""
    ap = argparse.ArgumentParser(prog="agentflow")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for verb, (_target, help_text) in cli_registry.VERBS.items():
        sub.add_parser(verb, help=help_text)
    return ap


def _front_door_fallback(args_in: list[str]) -> int | None:
    """Bare provider-kind launch (`agentflow devin` / `agentflow claude`).

    This is deliberately a dynamic positional fallback, not frozen verbs in
    cli_registry: provider kinds are catalog entries, and the static verb table
    is consulted first so a future registered verb always wins a collision.
    Only one bare word takes this path; `agentflow agent launch <kind>` is the
    explicit form.
    """
    if len(args_in) != 1 or not args_in[0] or args_in[0].startswith("-"):
        return None
    from agentflow_loop.cli_commands._shared import load_settings
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import front_door
    outcome = front_door.launch_employee(settings, args_in[0])
    print(outcome.message)
    return 0 if outcome.ok else 1


def main(argv: list[str] | None = None) -> int:
    hidden_children.install()           # windowless pythonw: hide git/gh/uv child consoles
    _console_safe()
    args_in = sys.argv[1:] if argv is None else list(argv)
    if not args_in or args_in[0] not in COMMANDS:
        front_door_rc = _front_door_fallback(args_in)
        if front_door_rc is not None:
            return front_door_rc
        _full_parser().parse_args(args_in)      # prints help / the usage error and exits
        return 1
    mod = cli_registry.load(args_in[0])
    ap = argparse.ArgumentParser(prog="agentflow")
    sub = ap.add_subparsers(dest="cmd", required=True)
    mod.add_parser(sub)
    args = ap.parse_args(args_in)
    return mod.dispatch(args)


if __name__ == "__main__":
    raise SystemExit(main())
