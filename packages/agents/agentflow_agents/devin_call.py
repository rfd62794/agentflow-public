"""`devin -p` for the specialist lanes - the `[agents] harness = "devin"` client.

The same read-only role config the tick's devin review branch builds
(agentflow_loop.deps run_headless, harness == "devin"): no Write() grant, no
push grant - the verdict travels back over stdout. `devin -p` prints plain
text: there is no JSON envelope, so the role contract (fenced json / verdict
text) lives in the text itself, the callable returns stdout stripped, and
empty stdout is a RunnerError. No session registration - with no envelope
there is no session id to record.

The model comes from the install's [dispatch] lanes (cheap_model, then
default_model), not a claude-slug [agents] lane entry - which is why the
devin harness needs no lane entries at all.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Callable

from agentflow_agents.runner import RunnerError

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def devin_call(settings, *, timeout_s: float) -> Callable[[str], str]:
    """A prompt -> text callable that runs one `devin -p` per call."""
    from agentflow_loop import headless
    from directive_queue_mcp import config as queue_config, runner as dq_runner

    cli = getattr(settings, "devin_cli", None) or queue_config.devin_cli_path() or "devin"
    # The lane slugs come from THIS install's toml, not the ambient env - the
    # same _cfg_env deps.py builds so `devin --model` never gets a claude slug.
    env = {"AGENTFLOW_CONFIG": str(settings.source)}
    model = queue_config.cheap_model(env) or queue_config.default_model(env)
    if not model:
        raise RunnerError(
            "no devin model configured ([dispatch] cheap_model or default_model in "
            "agentflow.toml); specialists are disabled")
    cfg = dq_runner.write_devin_config(
        Path(settings.state_dir) / "agentflow-devin-review.json",
        repo_root=Path(settings.workspace),
        extra_env={"AGENTFLOW_CONFIG": str(settings.source)},
        rules=(queue_config.READONLY_ALLOW_RULES,
               queue_config.DEVIN_DENY_RULES + queue_config.READONLY_EXTRA_DENY_RULES))

    def call(prompt: str) -> str:
        resolved = shutil.which(cli) or cli
        argv = headless.build_command(resolved, prompt, cfg, model, harness="devin")
        try:
            result = subprocess.run(argv, capture_output=True, text=True,
                                    encoding="utf-8", errors="replace", timeout=timeout_s,
                                    creationflags=_NO_WINDOW, stdin=subprocess.DEVNULL,
                                    env=headless.child_env())
        except subprocess.TimeoutExpired:
            raise RunnerError(f"model call timed out after {timeout_s:g}s")
        except OSError as exc:
            raise RunnerError(f"could not start {cli}: {exc}")
        out = (result.stdout or "").strip()
        if not out:
            tail = ((result.stdout or "") + (result.stderr or "")).strip()[-300:]
            raise RunnerError(f"model call produced no result: {tail or 'no output'}")
        return out

    return call
