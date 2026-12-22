"""How the queue-MCP launcher starts its server child.

Binary pipes, no console window, and a kill-on-close Job Object on Windows so
an orphaned child never holds the checkout's .venv. Split out of launcher.py
so the proxy core stays thin; the launcher re-exports these names.
"""

from __future__ import annotations

import os
import subprocess

CREATE_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def _job_helpers():
    """The loop package's tested kill-on-close Job Object helpers, lazily bound."""
    try:
        from agentflow_loop import opencode_agent_proc
        return (opencode_agent_proc._make_job, opencode_agent_proc._job_add,
                opencode_agent_proc._job_close)
    except Exception:                                                    # noqa: BLE001
        return None, None, None


def _job_close(job) -> None:
    if job is None:
        return
    _, _, close = _job_helpers()
    if close is not None:
        close(job)


class SpawnedChild:
    def __init__(self, proc, job):
        self.proc = proc
        self.job = job

    def __getattr__(self, name):
        return getattr(self.proc, name)

    def terminate(self):
        try:
            self.proc.terminate()
        except OSError:
            pass
        _job_close(self.job)
        self.job = None


def default_spawn(argv):
    """Spawn the real server: binary pipes, no window, kill-on-close job."""
    make_job, job_add, _ = _job_helpers()
    job = make_job() if make_job is not None else None
    # CREATE_NO_WINDOW is 0 off Windows, which Popen accepts there unchanged.
    proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            bufsize=0, creationflags=CREATE_NO_WINDOW)
    if job is not None and (job_add is None or not job_add(job, proc)):
        _job_close(job)
        job = None
    return SpawnedChild(proc, job)
