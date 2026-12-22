"""The `agentflow up` view: a plain refreshing terminal loop over
shell_overview.collect/render. No curses, no new dependency - clear screen
(ANSI), print, sleep, repeat. Ctrl-C exits cleanly with 0. `--once` (or a
non-TTY stdout) draws a single frame and returns - the testable form.
"""

from __future__ import annotations

import sys
import time

from agentflow_loop import shell_overview

#: Minimum seconds between frames - the view is a glance, not a poller.
MIN_EVERY_S = 1.0
DEFAULT_EVERY_S = 5.0

_CLEAR = "\033[2J\033[H"


def once(settings, *, sources=None, width: int = 80, out=None) -> int:
    """Draw one frame; the form --once and a piped stdout both take."""
    print_fn = out or print
    overview = shell_overview.collect(settings, sources=sources)
    print_fn(shell_overview.render(overview, width))
    return 0


def show(settings, *, every_s: float = DEFAULT_EVERY_S, once_only: bool = False,
         sources=None, sleep=None, out=None, is_tty=None, width: int = 80) -> int:
    """The attach half of `up`: refresh until Ctrl-C (exit 0). Never loops when
    the output is not a terminal - a piped `up` prints one frame."""
    if once_only or not (sys.stdout.isatty() if is_tty is None else is_tty):
        return once(settings, sources=sources, width=width, out=out)
    sleep = sleep or time.sleep
    print_fn = out or print
    every = max(MIN_EVERY_S, float(every_s or DEFAULT_EVERY_S))
    try:
        while True:
            overview = shell_overview.collect(settings, sources=sources)
            print_fn(_CLEAR + shell_overview.render(overview, width))
            sleep(every)
    except KeyboardInterrupt:
        return 0
