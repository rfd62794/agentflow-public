"""Row-log dedupe: unchanged keep/reported rows do not re-log every pass."""

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import janitor
from agentflow_loop.janitor_logdedupe import LogDedupe

NOW = datetime(2026, 10, 10, 15, 0, 0, tzinfo=timezone.utc)
NAME = "Repo--repo-thing-directive"


def settings(tmp_path, relog_hours=24):
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    cfg = {"enabled": True, "dry_run": False,
           "kinds": {"done_worktrees": True}, "relog_hours": relog_hours}
    return SimpleNamespace(state_dir=tmp_path / "sd", workspace=ws,
                           protected=frozenset(), janitor=cfg)


def seams(tmp_path):
    root = tmp_path / "wt"
    root.mkdir(exist_ok=True)
    proc = {"pid": 1, "ppid": 0, "name": "System", "created": NOW.timestamp(),
            "cmdline": "system idle"}
    return SimpleNamespace(worktrees_root=lambda: root,
                           git=lambda repo, *a: (0, ""),
                           pid_alive=lambda pid: False,
                           list_processes=lambda: [proc],
                           is_protected=lambda r: False,
                           repos=lambda: [], temp_root=lambda: tmp_path / "temp")


def directive_text(status):
    return ("# Thing Directive\n\n<!-- queue:start -->\n## Queue\n\n"
            "| Field | Value |\n|---|---|\n"
            f"| Status | {status} |\n"
            "| Branch | directive/repo-thing-directive |\n\n"
            "**Status log**\n- created\n<!-- queue:end -->\n")


def fixture(tmp_path, status="In progress"):
    repo = tmp_path / "ws" / "Repo"
    directive = repo / "docs" / "directives" / "Thing_Directive.md"
    directive.parent.mkdir(parents=True, exist_ok=True)
    directive.write_text(directive_text(status), encoding="utf-8")
    path = tmp_path / "wt" / NAME
    path.mkdir(parents=True, exist_ok=True)
    admin = repo / ".git" / "worktrees" / NAME
    admin.mkdir(parents=True, exist_ok=True)
    (path / ".git").write_text(f"gitdir: {admin}\n", encoding="utf-8")
    old = (NOW - timedelta(hours=3)).timestamp()
    os.utime(path, (old, old))
    return directive, path


def log_lines(st):
    p = Path(st.state_dir) / "janitor.jsonl"
    return ([json.loads(line) for line in p.read_text(encoding="utf-8").splitlines()
             if line.strip()] if p.exists() else [])


def row_records(st):
    return [r for r in log_lines(st)
            if r.get("kind") == "done_worktrees" and "class" in r]


def pass_records(st):
    return [r for r in log_lines(st) if r.get("kind") == "pass"]


def run(st, sm, now=NOW):
    return janitor.janitor_pass(st, now, kinds={"done_worktrees"}, seams=sm)


def test_unchanged_rows_log_once_then_report_unchanged_until_they_change(tmp_path):
    st = settings(tmp_path)
    sm = seams(tmp_path)
    directive, _path = fixture(tmp_path)

    run(st, sm)
    assert len(row_records(st)) == 1

    run(st, sm)
    assert len(row_records(st)) == 1
    assert pass_records(st)[-1]["unchanged_rows"] == 1

    directive.write_text(directive_text("Blocked"), encoding="utf-8")
    run(st, sm)
    rows = row_records(st)
    assert len(rows) == 2
    assert rows[-1]["row"] == "Blocked"
    assert pass_records(st)[-1].get("unchanged_rows", 0) == 0


def test_unchanged_rows_relog_after_relog_hours(tmp_path):
    st = settings(tmp_path, relog_hours=24)
    sm = seams(tmp_path)
    fixture(tmp_path)
    run(st, sm)
    run(st, sm)
    assert len(row_records(st)) == 1

    run(st, sm, NOW + timedelta(hours=25))
    assert len(row_records(st)) == 2


def test_small_bytes_deltas_stay_deduped_but_crossing_a_mib_logs(tmp_path):
    st = settings(tmp_path)
    ctx = {"dedupe": LogDedupe(st, 24), "unchanged_rows": 0}
    entry = {"kind": "done_worktrees", "path": "x", "class": "keep",
             "reason": "dirty", "row": "Done", "bytes": 10 * 1024 * 1024}
    assert janitor._log_row(st, dict(entry), ctx, now=NOW)
    entry["bytes"] += 512 * 1024
    assert not janitor._log_row(st, dict(entry), ctx, now=NOW)
    entry["bytes"] += 600 * 1024
    assert janitor._log_row(st, dict(entry), ctx, now=NOW)
    ctx["dedupe"].flush()
