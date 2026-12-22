"""The SIGTERM / exit-143 death cause - one cause, two classifier-table entries.

Dead_Run_Cause_Classifier_Directive (2026-10-11): the one dead-run cause the
seed table still lacked is a terminated process - POSIX SIGTERM surfacing as
exit code 143 (128+15) or -15, a host shutdown, janitor or operator kill. It
is not a failure of the work, so the policy is the existing bounded requeue.

Like silent_exit before it, Signature.facts is AND-only, so the cause occupies
two entries: sigterm_killed_log fires when the log tail itself reports the
kill, sigterm_killed_exit when only the .exit.json records it. Both resolve to
the one POLICY through death_classifier.POLICIES, and both sit last in
SIGNATURES so a refusal or a dirty worktree still wins over the kill.

SIGNATURE and POLICY are built lazily (PEP 562): this module needs
death_classifier's Signature/Policy types, and death_classifier extends its
tables with these objects - constructing them at import time would deadlock
the circular import whenever this module is imported first.
"""

from __future__ import annotations

import re

#: What the tail says on a kill: the shell's "exit code[: ]143" line, the
#: signal's own name, or the bare "Terminated" a wrapper prints.
_LOG_RE = re.compile(r"exit code:? ?143|\bSIGTERM\b|Terminated", re.I)

_NOTE = ("death-classifier: {reason} - the process was terminated (SIGTERM / "
         "exit 143: host shutdown, janitor or operator kill), not a failure "
         "of the work; check the worktree, requeued once")


def __getattr__(name: str):
    """Build the table entries on first access, then cache them in globals so
    every later read returns the same objects."""
    if name == "SIGNATURE":
        from agentflow_loop import death_classifier as dc
        value = (dc.Signature("sigterm_killed_log", _LOG_RE),
                 dc.Signature("sigterm_killed_exit", dc._ANY_LOG,
                              ("exit_code_sigterm",)))
    elif name == "POLICY":
        from agentflow_loop import death_classifier as dc
        value = dc.Policy("requeue", max_requeues=1, note_template=_NOTE)
    else:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    globals()[name] = value
    return value
