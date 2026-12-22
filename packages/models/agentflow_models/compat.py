"""The model x task-category compat probe — a port of OpenClaw's
``model_compat_suite.py`` onto this repo's ``call_model`` seam.

Runs each registered model (agentflow_models.registry) against a fixed probe
task set and records pass/fail per category under
``state_dir/models/model_compat_results.json`` — never in the checkout. The
recorded results feed lane resolution: registry.refusal() reads the latest
file and refuses a model it shows failing, so the probe IS the quarantine
list's writer (quarantine lives in state, never in agentflow.toml).

The port keeps the reference's shape — the task list, run_one's success/
failure recording, the summary table — and drops its OpenClaw-specific paths
and subprocess CLI call. Where the reference probed an MCP ``tool_call`` (a
capability this seam does not grant — the lane calls carry no tools), the
second task here probes the contract this repo actually enforces on cheap
models: emitting one parseable JSON verdict object (runner's verifier_json).
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

RESULTS_NAME = "model_compat_results.json"


@dataclass(frozen=True)
class Task:
    """One probe category: a prompt and a check on the answer text."""
    id: str
    message: str
    check: Callable[[str], bool]


def _json_verdict(text: str) -> bool:
    """The answer carries a parseable JSON object with a PASS/FLAG verdict —
    the roster's verifier_json contract in miniature."""
    start = text.find("{")
    while start != -1:
        try:
            data, _ = json.JSONDecoder().raw_decode(text, start)
        except (json.JSONDecodeError, ValueError):
            start = text.find("{", start + 1)
            continue
        if isinstance(data, dict):
            return str(data.get("verdict") or "").upper() in ("PASS", "FLAG")
        start = text.find("{", start + 1)
    return False


TASKS = (
    Task(
        id="short_reply",
        message="Reply with exactly: OK",
        check=lambda text: "OK" in (text or ""),
    ),
    Task(
        id="json_contract",
        message=(
            "Reply with only a single JSON object, no prose and no code "
            'fence: {"verdict": "PASS", "explanation": "probe", "issues": []}'
        ),
        check=_json_verdict,
    ),
)


def results_file(state_dir: Path) -> Path:
    """Where probe runs are recorded: <state_dir>/models/<RESULTS_NAME>."""
    return Path(state_dir) / "models" / RESULTS_NAME


def load_results(path: Path) -> dict | None:
    """The last probe document, or None when missing/unreadable/malformed."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        return None
    return data


def run_one(spec: str, task: Task, call_model: Callable[[str, str], str],
            clock: Callable[[], float] = time.monotonic) -> dict:
    """One model x one task. Never raises: a dead call is a recorded failure,
    the same failure surface the reference's harness_timeout/unparseable
    cases record."""
    start = clock()
    try:
        text = call_model(spec, task.message)
    except Exception as exc:
        return {"model": spec, "task": task.id, "ok": False,
                "error": (str(exc) or type(exc).__name__)[:200],
                "duration_s": round(clock() - start, 1)}
    duration = round(clock() - start, 1)
    text = text if isinstance(text, str) else ""
    passed = task.check(text)
    return {"model": spec, "task": task.id, "ok": bool(passed),
            "error": None if passed else "check_failed",
            "duration_s": duration,
            "text_preview": text[:150]}


def run(state_dir: Path, *, call_model: Callable[[str, str], str],
        models: list[str] | None = None, timeout_seconds: float = 60.0,
        now: datetime | None = None,
        clock: Callable[[], float] = time.monotonic) -> dict:
    """Probe `models` (default: every registry row) against TASKS and write the
    results document under state_dir. Returns the document.

    `call_model` is the seam: (spec, prompt) -> answer text. Tests pass a
    fake; production wiring (agentflow_loop.models `models compat`) builds one
    out of agentflow_agents.runner.spec_call - `claude -p` with the existing
    env handling. `timeout_seconds` is recorded for provenance; the real
    timeout lives inside the seam's own call.
    """
    if models is None:
        from agentflow_models import registry
        models = registry.load().names()
    results = [run_one(spec, task, call_model, clock)
               for spec in models for task in TASKS]
    doc = {
        "run_at": (now or datetime.now().astimezone()).isoformat(timespec="seconds"),
        "timeout_seconds": timeout_seconds,
        "results": results,
    }
    target = results_file(state_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    return doc


def summary_text(doc: dict) -> str:
    """The reference's === SUMMARY === table: one line per model, one
    task=PASS/FAIL(duration) cell per category."""
    results = doc.get("results") or []
    by_model: dict[str, dict[str, dict]] = {}
    for row in results:
        if isinstance(row, dict) and row.get("model"):
            by_model.setdefault(str(row["model"]), {})[str(row.get("task"))] = row
    lines = []
    for model, tasks in by_model.items():
        parts = []
        for task in TASKS:
            row = tasks.get(task.id)
            if row is None:
                parts.append(f"{task.id}=MISSING")
            else:
                verdict = "PASS" if row.get("ok") else "FAIL"
                parts.append(f"{task.id}={verdict}({row.get('duration_s')}s)")
        lines.append(f"{model}: " + "  ".join(parts))
    return "\n".join(lines) if lines else "no probe results"
