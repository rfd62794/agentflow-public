"""Run records: one JSON file per run, the harness's only state.

Files rather than a database, for the same reason the directive queue keeps its
state in the directive files: when supervision goes wrong at 3am, a human with an
editor must be able to read and repair it.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path

from devin_cli_mcp import config

STATES = (
    "running",
    "reported",
    "refused",
    "stalled",
    "exited_unreported",
    "work_uncommitted",
    "verified",
    "failed_verification",
    "lost-at-boot",
)


@dataclass
class RunRecord:
    session_id: str
    repo: str
    directive: str
    worktree: str
    branch: str | None
    model: str | None
    pid: int
    started: str
    state: str
    last_activity: str
    turns: int = 0
    resumes: int = 0
    refusals_seen: int = 0
    pre_launch_sessions: list[str] = field(default_factory=list)
    slug: str = ""
    # The queue-dispatched run's own ULID (service._dispatch's spawn_env); the
    # exact key silver joins this record to its -> In progress note by. Records
    # written before the key existed - and interactive dispatch()es - carry None.
    agent_id: str | None = None
    refused_command: str | None = None
    verification: dict | None = None
    cost: dict = field(default_factory=lambda: {"credits": 0.0, "acu": 0.0})
    log: str | None = None
    export: str | None = None
    note: str | None = None
    uncommitted: list[str] | None = None
    last_message: str | None = None
    # The permissions config the run was launched with; a resume must reuse it (2026-09-22:
    # resumes launched without one had every tool call rejected, then hit the resume cap).
    devin_config: str | None = None
    # Sandbox rejections resume on their own counter (rejection_resume.py), not
    # on `resumes` - a refusal is a prompt problem, not a crash.
    rejection_resumes: int = 0
    # The launched process's creation time (Unix epoch float). Windows recycles
    # pids, so pid_alive compares it to the live process's start before calling
    # a recorded pid alive. Records written before the stamp carry None and
    # keep the old pid-only check.
    proc_started: float | None = None

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "RunRecord":
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**known)


def _path(session_id: str) -> Path:
    return Path(config.RUNS_DIR) / f"{session_id}.json"


def save(record: RunRecord) -> Path:
    if record.state not in STATES:
        raise ValueError(f"unknown state {record.state!r}; use one of {STATES}")
    target = _path(record.session_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix(".json.tmp")
    temp.write_text(json.dumps(record.to_dict(), indent=2), encoding="utf-8")
    os.replace(temp, target)
    return target


def rename(old_id: str, record: RunRecord) -> Path:
    """Re-key a run file: save under the record's session_id, drop the old name.

    The record is written under its provisional slug at dispatch and renamed
    once the real session id binds, so there is exactly one file per run.
    """
    target = save(record)
    if old_id != record.session_id:
        _path(old_id).unlink(missing_ok=True)
    return target


def load(session_id: str) -> RunRecord | None:
    path = _path(session_id)
    if not path.exists():
        return None
    try:
        return RunRecord.from_dict(json.loads(path.read_text(encoding="utf-8")))
    except (json.JSONDecodeError, OSError, TypeError):
        return None


def all_records() -> list[RunRecord]:
    directory = Path(config.RUNS_DIR)
    if not directory.exists():
        return []
    out = []
    for path in sorted(directory.glob("*.json")):
        try:
            out.append(RunRecord.from_dict(json.loads(path.read_text(encoding="utf-8"))))
        except (json.JSONDecodeError, OSError, TypeError):
            continue
    return out


def for_directive(repo: str, directive: str) -> RunRecord | None:
    matches = [
        r
        for r in all_records()
        if r.repo.lower() == repo.lower() and r.directive.lower() == directive.lower()
    ]
    if not matches:
        return None
    return max(matches, key=lambda r: r.started)
