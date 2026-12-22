"""janitor_readiness: per-kind previews, verdicts, reporting and CLI safety."""

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import janitor
from agentflow_loop import janitor_readiness
from agentflow_loop.cli_commands import janitor as janitor_cli

NOW = datetime(2026, 12, 12, 15, 0, 0, tzinfo=timezone.utc)


def settings(tmp_path, janitor_cfg=None, protected=frozenset()):
    ws = tmp_path / "ws"
    sd = tmp_path / "sd"
    ws.mkdir(exist_ok=True)
    sd.mkdir(exist_ok=True)
    return SimpleNamespace(state_dir=sd, workspace=ws, protected=protected,
                           dispatch_logs=sd / "dispatch_logs",
                           janitor=janitor_cfg or {})


def cfg_with(*enabled):
    return {"enabled": True, "dry_run": False,
            "kinds": {kind: kind in enabled for kind in janitor.KINDS}}


def seams(repos=()):
    return SimpleNamespace(repos=lambda: list(repos))


def empty_out():
    return {"reaped": [], "reported": [], "skipped": [], "purged": [],
            "errors": [], "deferred": [], "candidates": []}


def fake_pass(monkeypatch, outputs=None):
    """Install a canned janitor_pass and return its call list."""
    outputs = outputs or {}
    calls = []

    def fake(settings_arg, now, *, dry_run, kinds, seams, budget_s):
        kind = next(iter(kinds))
        calls.append({"settings": settings_arg, "now": now, "dry_run": dry_run,
                      "kind": kind, "kinds": set(kinds), "seams": seams,
                      "budget_s": budget_s})
        out = outputs.get(kind, empty_out())
        return {key: (list(value) if isinstance(value, list) else value)
                for key, value in out.items()}

    monkeypatch.setattr(janitor, "janitor_pass", fake)
    return calls


def row(report, kind):
    return next(item for item in report["kinds"] if item["kind"] == kind)


def write_pass_record(st, errors=0, error_texts=(), dry_run=False):
    log = Path(st.state_dir) / "janitor.jsonl"
    record = {"kind": "pass", "dry_run": dry_run, "errors": errors,
              "error_texts": list(error_texts), "ts": NOW.isoformat()}
    log.write_text(json.dumps(record) + "\n", encoding="utf-8")


def queue_text(status):
    return ("<!-- queue:start -->\n## Queue\n\n"
            "| Field | Value |\n|---|---|\n"
            f"| Status | {status} |\n\n<!-- queue:end -->\n")


def test_build_previews_each_built_kind_once_with_the_budget(tmp_path, monkeypatch):
    st = settings(tmp_path, cfg_with())
    sm = seams()
    calls = fake_pass(monkeypatch)
    report = janitor_readiness.build(st, NOW, sm, 7.5)

    assert len(calls) == len(janitor.KINDS)
    assert [call["kind"] for call in calls] == list(janitor.KINDS)
    assert all(call["dry_run"] is True for call in calls)
    assert all(call["kinds"] == {call["kind"]} for call in calls)
    assert all(call["budget_s"] == 7.5 for call in calls)
    assert not set(janitor.NOT_YET_BUILT) & {call["kind"] for call in calls}

    root = Path(st.state_dir) / "janitor"
    assert sorted(path.name for path in root.iterdir()) == ["readiness.json", "readiness.md"]
    assert not (Path(st.state_dir) / "janitor.jsonl").exists()
    assert not (root / "cursors.json").exists()
    assert not (root / "dir_sizes.json").exists()
    assert report["report_json"] == str(root / "readiness.json")
    assert report["report_md"] == str(root / "readiness.md")


def test_fake_passes_yield_ready_and_not_built_verdicts(tmp_path, monkeypatch):
    st = settings(tmp_path, cfg_with())
    fake_pass(monkeypatch)
    report = janitor_readiness.build(st, NOW, seams(), 5)

    assert row(report, "orphan_processes")["verdict"] == "ready"
    assert row(report, "review_clones")["verdict"] == "not built"
    assert row(report, "leases")["why"] == "leases self-clean on read; nothing to reap"
    assert row(report, "orphan_processes")["would_reap"] == 0
    assert row(report, "orphan_processes")["candidates"] == []


def test_enabled_healthy_and_degraded_verdicts_read_the_last_real_pass(tmp_path, monkeypatch):
    st = settings(tmp_path, cfg_with("orphan_processes"))
    write_pass_record(st, errors=0)
    fake_pass(monkeypatch)
    report = janitor_readiness.build(st, NOW, seams(), 5)
    assert row(report, "orphan_processes")["verdict"] == "enabled healthy"

    write_pass_record(st, errors=1, error_texts=("orphan_processes: boom",))
    report = janitor_readiness.build(st, NOW, seams(), 5)
    assert row(report, "orphan_processes")["verdict"] == \
        "enabled degraded: orphan_processes: boom"


def test_ready_after_when_the_guard_directive_is_not_done(tmp_path, monkeypatch):
    st = settings(tmp_path, cfg_with())
    fake_pass(monkeypatch)
    report = janitor_readiness.build(st, NOW, seams(), 5)
    assert row(report, "dispatch_worktrees")["verdict"] == \
        "ready after Janitors_Enable_Remaining_Kinds_Directive.md"
    assert row(report, "review_worktrees")["verdict"] == \
        "ready after Janitors_Enable_Remaining_Kinds_Directive.md"


def test_done_guard_directive_status_is_read_from_the_repo_text(tmp_path, monkeypatch):
    st = settings(tmp_path, cfg_with())
    target = (Path(st.workspace) / "SomeRepo" / "docs" / "directives" /
              "Janitors_Enable_Remaining_Kinds_Directive.md")
    target.parent.mkdir(parents=True)
    target.write_text(queue_text("Done"), encoding="utf-8")
    fake_pass(monkeypatch)
    report = janitor_readiness.build(st, NOW, seams(("SomeRepo",)), 5)
    assert row(report, "dispatch_worktrees")["verdict"] == "ready"
    assert row(report, "review_worktrees")["verdict"] == "ready"


def test_blocked_by_preview_error_budget_and_protected_candidate(tmp_path, monkeypatch):
    protected_candidate = str(Path(tmp_path) / "ws" / "RepoOne" / "inner")
    outputs = {
        "git_locks": {**empty_out(), "errors": ["git_locks: proof exploded"]},
        "done_worktrees": {**empty_out(),
                           "deferred": ["done_worktrees: preview budget spent at row 0 of 4"]},
        "publish_temp": {**empty_out(),
                         "candidates": [{"path": protected_candidate, "bytes": 12,
                                         "reason": "fixture candidate"}]},
    }
    st = settings(tmp_path, cfg_with(), protected=frozenset({"RepoOne"}))
    fake_pass(monkeypatch, outputs)
    report = janitor_readiness.build(st, NOW, seams(("Other",)), 5)

    assert row(report, "git_locks")["verdict"] == "blocked: git_locks: proof exploded"
    assert row(report, "done_worktrees")["verdict"] == \
        "blocked: done_worktrees: preview budget spent at row 0 of 4"
    verdict = row(report, "publish_temp")["verdict"]
    assert verdict.startswith("blocked: candidate ")
    assert "protected repo RepoOne" in verdict


def test_user_data_never_paths_block_but_workspace_children_are_excepted(tmp_path):
    st = settings(tmp_path, cfg_with())
    sm = seams(("RepoOne",))
    state_child = {"path": str(Path(st.state_dir) / "ledger.jsonl")}
    workspace_child = {"path": str(Path(st.workspace) / "ordinary-scratch")}
    workspace_itself = {"path": str(Path(st.workspace))}
    repo_child = {"path": str(Path(st.workspace) / "RepoOne" / "file.txt")}

    assert "user-data path" in janitor_readiness._candidate_guard_hit(st, sm, [state_child])
    assert janitor_readiness._candidate_guard_hit(st, sm, [workspace_child]) is None
    assert "user-data path" in janitor_readiness._candidate_guard_hit(st, sm, [workspace_itself])
    assert "user-data path" in janitor_readiness._candidate_guard_hit(st, sm, [repo_child])


def test_ready_rows_are_ordered_by_wave_and_carry_flip_and_reversal(tmp_path, monkeypatch):
    st = settings(tmp_path, cfg_with())
    outputs = {
        "git_locks": {**empty_out(), "errors": ["git_locks: not ready"]},
        "dispatch_worktrees": {**empty_out()},
        "review_worktrees": {**empty_out()},
    }
    fake_pass(monkeypatch, outputs)
    report = janitor_readiness.build(st, NOW, seams(), 5)

    ready = [kind for kind in report["ready_order"] if kind in
             ("orphan_processes", "resurface", "main_red", "session_worktrees")]
    assert ready == ["orphan_processes", "main_red", "resurface", "session_worktrees"]
    orphan = next(f for f in report["recommended"] if f["kind"] == "orphan_processes")
    assert orphan["key"] == "[janitor.kinds] orphan_processes = true"
    assert "orphan_processes" in orphan["reversal"]


def test_apply_and_act_modes_are_forced_back_to_report_only(tmp_path, monkeypatch):
    cfg = cfg_with()
    cfg["main_red"] = {"apply": True}
    cfg["devin_store"] = {"mode": "act"}
    st = settings(tmp_path, cfg)
    calls = fake_pass(monkeypatch)
    report = janitor_readiness.build(st, NOW, seams(), 5)

    by_kind = {call["kind"]: call for call in calls}
    assert by_kind["main_red"]["settings"].janitor["main_red"]["apply"] is False
    assert by_kind["devin_store"]["settings"].janitor["devin_store"]["mode"] == "report"
    assert st.janitor["main_red"]["apply"] is True
    assert st.janitor["devin_store"]["mode"] == "act"
    assert "report-only" in row(report, "main_red")["preview_note"]
    assert "report-only" in row(report, "devin_store")["preview_note"]


def test_candidate_fields_are_top_five_path_bytes_reason(tmp_path, monkeypatch):
    candidates = [{"path": str(tmp_path / "ws" / f"candidate-{i}",), "bytes": i,
                   "reason": f"reason {i}"} for i in range(7)]
    fake_pass(monkeypatch, {"done_worktrees": {**empty_out(), "candidates": candidates}})
    st = settings(tmp_path, cfg_with())
    report = janitor_readiness.build(st, NOW, seams(), 5)
    rows = row(report, "done_worktrees")["candidates"]

    assert len(rows) == 5
    assert rows[0] == {"path": str(tmp_path / "ws" / "candidate-0"),
                       "bytes": 0, "reason": "reason 0"}
    assert all(set(row) == {"path", "bytes", "reason"} for row in rows)


def test_written_report_paths_stay_inside_the_fixture(tmp_path, monkeypatch):
    st = settings(tmp_path, cfg_with())
    candidate = tmp_path / "ws" / "candidate"
    fake_pass(monkeypatch, {"done_worktrees": {**empty_out(),
                            "candidates": [{"path": str(candidate), "bytes": 1,
                                            "reason": "fixture"}]}})
    report = janitor_readiness.build(st, NOW, seams(), 5)
    data = json.loads(Path(report["report_json"]).read_text(encoding="utf-8"))
    paths = [data["report_json"], data["report_md"]]
    paths += [cand["path"] for item in data["kinds"] for cand in item["candidates"]]
    for text in paths:
        assert Path(text).resolve().is_relative_to(tmp_path.resolve())
    markdown = Path(report["report_md"]).read_text(encoding="utf-8")
    assert str(candidate) in markdown
    assert str(tmp_path.parent / "outside") not in markdown


def test_table_prints_the_required_columns(tmp_path, monkeypatch):
    st = settings(tmp_path, cfg_with())
    fake_pass(monkeypatch)
    report = janitor_readiness.build(st, NOW, seams(), 5)
    table = janitor_readiness.table_text(report)

    assert "| kind | wave | enabled | verdict | would-reap | seconds |" in table
    assert "| orphan_processes | 1 | false | ready | 0 |" in table
    assert "| review_clones | - | false | not built | 0 |" in table


def test_janitor_kinds_runbook_carries_the_staged_enable_procedure():
    path = Path(__file__).resolve().parents[3] / "docs" / "janitor-kinds.md"
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()

    assert len(lines) < 120
    assert "| kind | action | reversible | wave | owner directive |" in text
    assert "agentflow.toml.bak-<what>-<timestamp>" in text
    assert "uv run agentflow janitor --report" in text
    assert "uv run agentflow janitor --readiness --budget-s 120" in text
    assert "janitor/trash/<date>" in text
    assert "stay off on purpose" in text
    for kind in janitor.NOT_YET_BUILT:
        assert f"`{kind}`" in text
    assert "leases self-clean on read; nothing to reap" in text
    assert "wave 4" in text.lower()
    assert "reversal" in text


def test_readiness_cli_refuses_apply(tmp_path, monkeypatch, capsys):
    st = settings(tmp_path, cfg_with())
    monkeypatch.setattr(janitor_cli, "load_settings", lambda: st)
    args = SimpleNamespace(readiness=True, apply=True, report=False, json=False,
                           dry_run=False, kind=None, budget_s=5)
    assert janitor_cli.dispatch(args) == 2
    assert "refuses --apply" in capsys.readouterr().err


def test_readiness_cli_prints_the_table_and_report_path(tmp_path, monkeypatch, capsys):
    st = settings(tmp_path, cfg_with())
    monkeypatch.setattr(janitor_cli, "load_settings", lambda: st)
    fake_pass(monkeypatch)
    args = SimpleNamespace(readiness=True, apply=False, report=False, json=False,
                           dry_run=False, kind=None, budget_s=5)
    assert janitor_cli.dispatch(args) == 0
    out = capsys.readouterr().out
    assert "| kind | wave | enabled | verdict | would-reap | seconds |" in out
    assert "readiness.md:" in out


# --- review fixes: real Settings, reaped-row paths, fail-closed gate, per-kind errors


def real_settings(tmp_path, extra=""):
    """A real Settings (frozen dataclass with path properties), not a namespace."""
    from agentflow_loop import config
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    cfg_file = tmp_path / "agentflow.toml"
    cfg_file.write_text(f"""
[install]
name = "t"
workspace = "{ws.as_posix()}"
state_dir = "{(tmp_path / 'sd').as_posix()}"
[approvers]
humans = ["robert"]
[accounts.claude]
auth_method = "claude.ai"
org_id = "o"
[accounts.devin]
team_id = "d"
{extra}""", encoding="utf-8")
    return config.load(cfg_file)


def test_preview_settings_keep_real_settings_properties(tmp_path):
    st = real_settings(tmp_path, "[janitor.main_red]\napply = true\n")
    preview, note = janitor_readiness._preview_settings(st, "main_red")

    assert type(preview) is type(st)
    assert preview.dispatch_logs == st.dispatch_logs
    assert preview.janitor["main_red"]["apply"] is False
    assert st.janitor["main_red"]["apply"] is True
    assert "report-only" in note


def test_ghostbuster_preview_on_real_settings_does_not_raise(tmp_path):
    # seams=None: the pass builds its seams from the PREVIEW settings, so the
    # ghostbuster run-records reader sees exactly what readiness handed it. A
    # field-only copy dropped the dispatch_logs property and failed here with
    # "run records unreadable: ... no attribute 'dispatch_logs'".
    st = real_settings(tmp_path)
    preview, _ = janitor_readiness._preview_settings(st, "ghostbuster")
    out, _ = janitor_readiness._run_preview(preview, NOW, None, "ghostbuster", 30)

    errors = [str(e) for e in out.get("errors") or []]
    assert not [e for e in errors if "readiness preview failed" in e], errors
    assert not [e for e in errors if "dispatch_logs" in e], errors
    assert not [e for e in errors if "unreadable" in e], errors


def git_locks_row(lock):
    # git_locks.py: f"{KIND}: {lock} -> {action} ({proof})"
    return f"git_locks: {lock} -> would reap (age 900s, no live git process old enough to own it)"


def publish_temp_row(d):
    # janitor_publish_temp.py: f"{KIND}: {d} -> {'would remove' if dry else 'removed'} (empty)"
    return f"publish_temp: {d} -> would remove (empty)"


def test_reaped_row_under_a_repo_root_or_state_dir_is_not_ready(tmp_path, monkeypatch):
    st = settings(tmp_path, cfg_with())
    lock = Path(st.workspace) / "RepoOne" / ".git" / "index.lock"
    temp = Path(st.state_dir) / "publish-tmp" / "x1"
    fake_pass(monkeypatch, {
        "git_locks": {**empty_out(), "reaped": [git_locks_row(lock)]},
        "publish_temp": {**empty_out(), "reaped": [publish_temp_row(temp)]},
    })
    report = janitor_readiness.build(st, NOW, seams(("RepoOne",)), 5)

    git_row = row(report, "git_locks")
    assert git_row["verdict"].startswith("blocked: candidate ")
    assert str(lock) in git_row["verdict"]
    assert git_row["candidates"] == [{"path": str(lock), "bytes": None,
                                      "reason": "age 900s, no live git process old enough to own it"}]
    temp_row = row(report, "publish_temp")
    assert temp_row["verdict"].startswith("blocked: candidate ")
    assert "user-data path" in temp_row["verdict"]


def test_reaped_rows_outside_never_paths_stay_ready(tmp_path, monkeypatch):
    st = settings(tmp_path, cfg_with())
    temp = tmp_path / "elsewhere" / "publish-x"
    fake_pass(monkeypatch, {
        "publish_temp": {**empty_out(), "reaped": [publish_temp_row(temp),
                         "ghostbuster: repo/file.md - marked dead (ghost-pid-reuse)"]},
    })
    report = janitor_readiness.build(st, NOW, seams(("RepoOne",)), 5)
    assert row(report, "publish_temp")["verdict"] == "ready"
    assert [c["path"] for c in row(report, "publish_temp")["candidates"]] == [str(temp)]


def test_guard_checks_every_would_reap_path_not_just_the_top_five(tmp_path, monkeypatch):
    st = settings(tmp_path, cfg_with())
    safe = [publish_temp_row(tmp_path / "elsewhere" / f"p{i}") for i in range(6)]
    bad = publish_temp_row(Path(st.state_dir) / "p-bad")
    fake_pass(monkeypatch, {"publish_temp": {**empty_out(), "reaped": safe + [bad]}})
    report = janitor_readiness.build(st, NOW, seams(("RepoOne",)), 5)
    assert len(row(report, "publish_temp")["candidates"]) == 5
    assert "p-bad" in row(report, "publish_temp")["verdict"]


def test_never_list_lookup_failure_fails_closed(tmp_path, monkeypatch):
    st = settings(tmp_path, cfg_with())
    temp = tmp_path / "elsewhere" / "publish-x"
    fake_pass(monkeypatch, {"publish_temp": {**empty_out(),
                                             "reaped": [publish_temp_row(temp)]}})
    report = janitor_readiness.build(st, NOW, seams(()), 5)       # repos lookup empty
    verdict = row(report, "publish_temp")["verdict"]
    assert verdict.startswith("blocked: NEVER list unavailable")
    assert row(report, "orphan_processes")["verdict"] == "ready"  # nothing to check


def test_enabled_verdict_counts_only_this_kinds_errors(tmp_path, monkeypatch):
    st = settings(tmp_path, cfg_with("orphan_processes"))
    write_pass_record(st, errors=1, error_texts=("git_locks: boom",))
    fake_pass(monkeypatch)
    report = janitor_readiness.build(st, NOW, seams(), 5)
    assert row(report, "orphan_processes")["verdict"] == "enabled healthy"

    write_pass_record(st, errors=3, error_texts=())
    report = janitor_readiness.build(st, NOW, seams(), 5)
    assert row(report, "orphan_processes")["verdict"].startswith("enabled degraded: 3 error(s)")


def test_readiness_cli_refuses_kind_and_dry_run(tmp_path, monkeypatch, capsys):
    st = settings(tmp_path, cfg_with())
    monkeypatch.setattr(janitor_cli, "load_settings", lambda: st)
    calls = fake_pass(monkeypatch)
    cases = (("--kind", {"kind": "git_locks"}), ("--dry-run", {"dry_run": True}),
             ("--full", {"full": True}), ("--report", {"report": True}))
    for flag, extra in cases:
        fields = {"readiness": True, "apply": False, "report": False, "json": False,
                  "dry_run": False, "kind": None, "full": False, "budget_s": 5, **extra}
        assert janitor_cli.dispatch(SimpleNamespace(**fields)) == 2
        assert flag in capsys.readouterr().err
    assert calls == []


# --- re-review: only reapable candidate rows gate or show; robust row split


def dw_row(path, cls, reason, nbytes=None, row_name="AgentFlow/x.md"):
    """A janitor_done_worktrees._classify info dict, as it lands in candidates."""
    return {"class": cls, "path": str(path), "bytes": nbytes, "row": row_name,
            "reason": reason, "repo_root": None, "orphan": False}


def test_kept_protected_worktree_does_not_block_done_worktrees(tmp_path, monkeypatch):
    st = settings(tmp_path, cfg_with(), protected=frozenset({"AgentFlow"}))
    wt_root = tmp_path / "worktrees"
    kept = wt_root / "AgentFlow--x"
    reported = wt_root / "AgentFlow--shell"
    capped = wt_root / "AgentFlow--capped"
    fake_pass(monkeypatch, {"done_worktrees": {**empty_out(),
        "skipped": [f"done_worktrees: {kept} - protected repo (AgentFlow)",
                    f"done_worktrees: {capped} - max_per_pass reached"],
        "reported": [f"done_worktrees: {reported} - junction/symlink - never deleted"],
        "candidates": [dw_row(kept, "keep", "protected repo (AgentFlow)"),
                       dw_row(reported, "reported", "junction/symlink - never deleted", 10),
                       dw_row(capped, "keep", "max_per_pass reached", 20)]}})
    report = janitor_readiness.build(st, NOW, seams(("Other",)), 5)

    dw = row(report, "done_worktrees")
    assert dw["would_reap"] == 0
    assert dw["verdict"] == "ready"
    assert dw["candidates"] == []
    assert "AgentFlow--x" not in Path(report["report_md"]).read_text(encoding="utf-8")


def test_reapable_worktree_under_a_protected_path_blocks(tmp_path, monkeypatch):
    st = settings(tmp_path, cfg_with(), protected=frozenset({"AgentFlow"}))
    reapable = tmp_path / "worktrees" / "AgentFlow--done"
    reason = "row Done, clean, pushed, age 300m"
    fake_pass(monkeypatch, {"done_worktrees": {**empty_out(),
        # janitor_done_worktrees.py: f"{KIND}: {path} -> {action} ({info['reason']})"
        "reaped": [f"done_worktrees: {reapable} -> would delete ({reason})"],
        "candidates": [dw_row(reapable, "reapable", reason, 4096)]}})
    report = janitor_readiness.build(st, NOW, seams(("Other",)), 5)

    dw = row(report, "done_worktrees")
    assert dw["verdict"].startswith("blocked: candidate ")
    assert "protected repo AgentFlow" in dw["verdict"]
    assert dw["candidates"] == [{"path": str(reapable), "bytes": 4096, "reason": reason}]


def test_reaped_row_split_survives_arrows_in_path_and_proof(tmp_path):
    odd = tmp_path / "a -> b"
    dest = tmp_path / "sd" / "janitor" / "trash" / "2026-12-12" / "a -> b-1234abcd"
    rows = janitor_readiness._reaped_rows({"reaped": [
        f"publish_temp: {odd} -> would remove (empty)",
        f"session_worktrees: {odd} -> {dest} (aged, x -> y)",
        f"git_locks: {odd} -> would reap (age 9s, a -> b)",
    ]})
    assert [r["path"] for r in rows] == [str(odd)] * 3
    assert rows[0]["reason"] == "empty"
