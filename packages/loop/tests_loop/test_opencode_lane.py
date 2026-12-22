"""The opencode dispatch lane: eligibility, model pick, the bounded drain, the
dispatched-mode report and the beat line. No live opencode call, no live usage
read - every seam is a fake."""

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from agentflow_free.opencode_usage import WINDOW_NAMES, UsageReading, Window
from agentflow_loop import beat_report, opencode_agent, opencode_lane

RESET = datetime(2026, 12, 8, 23, 0, tzinfo=timezone.utc)
ALLOWED = ["AgentFlow", "RFDGameStudio"]


def _reading(percent=10.0, **over):
    windows = {name: Window("ok", float(percent), RESET) for name in WINDOW_NAMES}
    for name, value in over.items():
        windows[name] = Window("ok", float(value), RESET) if value is not None \
            else Window("unknown", None, None)
    return UsageReading(windows)


def _settings(tmp_path, **opencode):
    cfg = {"enabled": True, "allowed_repos": list(ALLOWED),
           "models": ["opencode-go/claude-haiku-5-5", "opencode-go/other-1"],
           "max_percent": 80}
    cfg.update(opencode)
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    return SimpleNamespace(opencode=cfg, state_dir=state, protected=frozenset({"Vault"}),
                           ledger_file=state / "ledger.jsonl")


def _row(repo="AgentFlow", file="Auto_untested-module-a.md", *, status="Queued",
         assigned="devin", policy="untested-module", needs=(), queued_at="2026-12-01 10:00",
         execute_on="local", branch=None):
    text = "# Auto\n"
    if needs:
        text += "\n## Sandbox needs\n\n" + "".join(f"- {rule}\n" for rule in needs)
    return opencode_lane.Row(repo, file, Path(file), status, assigned, policy, execute_on,
                             branch, queued_at, text)


def _cfg(tmp_path, **over):
    return opencode_lane.lane_config(_settings(tmp_path, **over))


# --- eligibility -------------------------------------------------------------------


def test_an_untested_module_row_on_an_allowed_repo_is_eligible(tmp_path):
    assert opencode_lane.row_reason(_row(needs=["Exec(uv run pytest)", "Read(packages/x.py)"]),
                                    _cfg(tmp_path), {"Vault"}) is None


def test_a_protected_repo_stays_unrouted_with_a_named_reason(tmp_path):
    cfg = _cfg(tmp_path, allowed_repos=ALLOWED + ["Vault"])
    assert opencode_lane.row_reason(_row(repo="Vault"), cfg, {"Vault"}) == "protected repo Vault"


def test_a_non_allowed_repo_stays_unrouted_with_a_named_reason(tmp_path):
    assert opencode_lane.row_reason(_row(repo="Elsewhere"), _cfg(tmp_path), set()) == \
        "repo Elsewhere is not in [opencode].allowed_repos"


def test_an_out_of_worktree_need_stays_unrouted_with_a_named_reason(tmp_path):
    for rule in ("Read(C:/Github/Other/notes.md)", "Read(../Other/x.py)",
                 "Copy(C:/src -> docs/x)", "Download(example.com)",
                 "mcp__directive-queue__set_directive_status", "Exec(git push origin)"):
        why = opencode_lane.row_reason(_row(needs=[rule]), _cfg(tmp_path), set())
        assert why and why.startswith("sandbox needs outside the lane:") and rule in why, rule


def test_a_hand_written_row_without_the_policy_stamp_is_never_rerouted(tmp_path):
    assert opencode_lane.row_reason(_row(policy=None), _cfg(tmp_path), set()) == \
        "Policy none is not opted into the opencode lane"
    assert "not opted into" in opencode_lane.row_reason(_row(policy="docs-gap"),
                                                       _cfg(tmp_path), set())


def test_a_human_row_a_wrong_status_and_unmet_deps_are_refused(tmp_path):
    cfg = _cfg(tmp_path)
    assert opencode_lane.row_reason(_row(assigned="robert"), cfg, set()) == \
        "assigned to a human (robert)"
    assert opencode_lane.row_reason(_row(status="In progress"), cfg, set()) == \
        "status In progress is not Queued/Approved"
    assert opencode_lane.row_reason(_row(), cfg, set(), unmet=lambda r: ["Dep.md not Done"]) == \
        "unmet dependencies: Dep.md not Done"
    assert opencode_lane.row_reason(_row(status="Approved"), cfg, set()) is None


def test_a_disabled_lane_takes_nothing(tmp_path):
    assert "disabled" in opencode_lane.row_reason(_row(), _cfg(tmp_path, enabled=False), set())


# --- model source ------------------------------------------------------------------


def _registry(tmp_path, rows, *, age_s=0):
    root = tmp_path / "state" / "opencode"
    root.mkdir(parents=True, exist_ok=True)
    path = root / "models.json"
    path.write_text(json.dumps({"models": rows}), encoding="utf-8")
    stamp = time.time() - age_s
    os.utime(path, (stamp, stamp))
    return opencode_lane.load_registry(tmp_path / "state")


def test_a_fresh_registry_answers_before_the_toml_list(tmp_path):
    reg = _registry(tmp_path, [{"id": "opencode-go/claude-haiku-5-5", "scope": "unknown"},
                               {"id": "opencode-go/other-1", "scope": "ok"}])
    assert opencode_lane.pick_model(_cfg(tmp_path), reg) == ("opencode-go/other-1", "registry")


def test_a_stale_or_missing_registry_falls_back_to_the_toml_list(tmp_path):
    assert opencode_lane.pick_model(_cfg(tmp_path), opencode_lane.load_registry(
        tmp_path / "state")) == ("opencode-go/claude-haiku-5-5", "toml")
    stale = _registry(tmp_path, [{"id": "opencode-go/other-1", "scope": "ok"}],
                      age_s=opencode_lane.REGISTRY_FRESH_S + 60)
    assert stale[2] is False
    assert opencode_lane.pick_model(_cfg(tmp_path), stale) == \
        ("opencode-go/claude-haiku-5-5", "toml")


def test_a_refused_model_is_never_picked(tmp_path):
    reg = _registry(tmp_path, [{"id": "opencode-go/claude-haiku-5-5", "scope": "refused"},
                               {"id": "opencode-go/other-1", "scope": "refused"}])
    model, why = opencode_lane.pick_model(_cfg(tmp_path), reg)
    assert model is None and "no [opencode].models entry" in why
    stale_refused = (reg[0], set(), False)
    model, why = opencode_lane.pick_model(_cfg(tmp_path), stale_refused)
    assert model is None and why == "every [opencode].models entry is refused"


# --- the drain ---------------------------------------------------------------------


def _seams(rows, *, readings=None, live=(), launch_result=None):
    calls = SimpleNamespace(usage=0, launched=[])
    readings = list(readings) if readings is not None else None

    def usage():
        calls.usage += 1
        if readings is None:
            return _reading(10)
        return readings.pop(0) if len(readings) > 1 else readings[0]

    def launch(row, model):
        calls.launched.append((row.repo, row.file, model))
        if launch_result is not None:
            return launch_result
        return {"status": "In progress", "pid": 4242, "branch": f"directive/{row.file[:-3]}"}

    seams = SimpleNamespace(
        rows=lambda: list(rows), unmet=lambda row: [], live=lambda: list(live),
        usage=usage, launch=launch, registry=lambda: (set(), set(), False),
        protected=lambda: frozenset({"Vault"}))
    return seams, calls


def _drain(tmp_path, seams, **kw):
    lines = []
    settings = _settings(tmp_path, **kw.pop("opencode", {}))
    code = opencode_lane.drain(settings, seams=seams, out=lines.append, **kw)
    return code, lines


def _rows(n):
    return [_row(file=f"Auto_untested-module-{i}.md", queued_at=f"2026-12-0{i + 1} 10:00")
            for i in range(n)]


def test_the_drain_launches_at_most_max_concurrent_oldest_first(tmp_path):
    rows = list(reversed(_rows(6)))
    seams, calls = _seams(rows)
    code, lines = _drain(tmp_path, seams)
    assert code == 0
    assert [f for _, f, _ in calls.launched] == [f"Auto_untested-module-{i}.md" for i in range(4)]
    assert len([line for line in lines if line.startswith("launched ")]) == 4
    assert lines[-1] == ("opencode drain: launched 4 of 6 eligible (0 ineligible); weekly 10%; "
                         "stopped: concurrency cap: 4 opencode runs live (max_concurrent 4)")


def test_max_concurrent_counts_runs_already_live_and_honours_the_key(tmp_path):
    live = [{"agent": "opencode", "repo": "RFDGameStudio", "file": "Auto_x.md"}]
    seams, calls = _seams(_rows(5), live=live)
    _code, lines = _drain(tmp_path, seams, opencode={"max_concurrent": 2})
    assert len(calls.launched) == 1
    assert "concurrency cap: 2 opencode runs live (max_concurrent 2)" in lines[-1]


def test_the_usage_reading_is_reread_before_every_launch(tmp_path):
    seams, calls = _seams(_rows(4), readings=[_reading(10), _reading(50), _reading(85)])
    _code, lines = _drain(tmp_path, seams)
    assert calls.usage == 3                    # one read per launch attempt
    assert len(calls.launched) == 2            # the third read crossed max_percent
    assert lines[-1].endswith("stopped: usage gate: rolling 85% >= max_percent 80")


def test_a_drain_that_launches_nothing_says_why(tmp_path):
    seams, calls = _seams(_rows(2), readings=[_reading(10, weekly=90)])
    code, lines = _drain(tmp_path, seams)
    assert code == 0 and calls.launched == []
    assert lines == ["opencode drain: launched none of 2 eligible - usage gate: weekly 90% >= "
                     "max_percent 80; weekly 90%"]

    live = [{"agent": "opencode", "repo": "X", "file": f"Auto_{i}.md"} for i in range(4)]
    seams, calls = _seams(_rows(2), live=live)
    _code, lines = _drain(tmp_path, seams)
    assert calls.launched == []
    assert "concurrency cap: 4 opencode runs live (max_concurrent 4)" in lines[-1]

    seams, calls = _seams([_row(repo="Vault"), _row(repo="Elsewhere", file="b.md")])
    _code, lines = _drain(tmp_path, seams)
    assert calls.launched == []
    assert lines[-1].startswith("opencode drain: launched none of 0 eligible - all 2 candidate "
                                "rows ineligible: ")
    assert "protected repo Vault (1)" in lines[-1]
    assert "repo Elsewhere is not in [opencode].allowed_repos (1)" in lines[-1]

    seams, _calls = _seams([])
    _code, lines = _drain(tmp_path, seams)
    assert "no Queued/Approved row carries an opted-in Policy (untested-module)" in lines[-1]


def test_never_two_opencode_runs_on_one_repo_branch(tmp_path):
    same = [_row(file="Auto_a.md", branch="directive/shared", queued_at="2026-12-01 10:00"),
            _row(file="Auto_b.md", branch="directive/shared", queued_at="2026-12-02 10:00")]
    seams, calls = _seams(same)
    _drain(tmp_path, seams)
    assert [f for _, f, _ in calls.launched] == ["Auto_a.md"]

    from directive_queue_mcp import worktree
    live = [{"agent": "devin", "repo": "AgentFlow", "file": "Auto_untested-module-0.md"}]
    assert worktree.branch_name("AgentFlow", "Auto_untested-module-0.md") == \
        opencode_lane.branch_of(_rows(1)[0])
    seams, calls = _seams(_rows(1), live=live)
    _code, lines = _drain(tmp_path, seams)
    assert calls.launched == []
    assert "a live run already holds" in lines[-1]


def test_a_refused_dispatch_is_printed_and_the_dry_run_launches_nothing(tmp_path):
    seams, calls = _seams(_rows(1), launch_result={"error": "preflight: needs: x"})
    code, lines = _drain(tmp_path, seams)
    assert code == 1
    assert lines[0] == "refused AgentFlow/Auto_untested-module-0.md: preflight: needs: x"
    assert "every launch refused" in lines[-1]

    seams, calls = _seams(_rows(2))
    code, lines = _drain(tmp_path, seams, dry_run=True, limit=1)
    assert code == 0 and calls.launched == []
    assert lines[0].startswith("would launch AgentFlow/Auto_untested-module-0.md on opencode: "
                               "model=opencode-go/claude-haiku-5-5 (toml)")
    assert lines[-1].endswith("stopped: --limit 1 reached")


def test_only_a_result_carrying_a_run_counts_as_launched(tmp_path):
    """service.approve answers a hold, a deferral or a self-claiming assignee
    without `error`; none of those started a run."""
    for answer, why in (
            ({"status": "Approved", "held": ["over budget", "Dep.md"]},
             "held for: over budget; Dep.md"),
            ({"status": "Approved", "dispatch": "deferred", "dispatch_on": "tower-b"},
             "dispatch deferred to tower-b"),
            ({"status": "Approved", "note": "Approved for claude-cloud; nothing dispatched"},
             "Approved for claude-cloud; nothing dispatched"),
            ({"status": "In progress", "pipeline": "build"},
             "no run started (status In progress)")):
        seams, calls = _seams(_rows(2), launch_result=answer)
        code, lines = _drain(tmp_path, seams, limit=1)
        assert code == 0
        assert len(calls.launched) == 2          # no slot spent on a row that never ran
        assert lines[0] == f"not launched AgentFlow/Auto_untested-module-0.md: {why}"
        assert not any(line.startswith("launched ") for line in lines)
        assert lines[-1] == ("opencode drain: launched none of 2 eligible - no run started: "
                             f"AgentFlow/Auto_untested-module-0.md: {why} (+1 more); weekly 10%")


# --- observability -----------------------------------------------------------------


def _ledger(settings, rows):
    Path(settings.ledger_file).write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def test_the_usage_line_counts_todays_runs_per_repo_and_the_weekly_window(tmp_path):
    settings = _settings(tmp_path)
    now = datetime(2026, 12, 8, 15, 0)
    _ledger(settings, [
        {"ts": "2026-12-08T09:00:00-05:00", "agent": "opencode", "task": "AgentFlow/directive/a"},
        {"ts": "2026-12-08T10:00:00-05:00", "agent": "opencode", "task": "AgentFlow/directive/b"},
        {"ts": "2026-12-08T11:00:00-05:00", "agent": "opencode",
         "task": "RFDGameStudio/directive/c"},
        {"ts": "2026-12-07T11:00:00-05:00", "agent": "opencode", "task": "AgentFlow/directive/d"},
        {"ts": "2026-12-08T11:00:00-05:00", "agent": "aider", "task": "AgentFlow/x"},
    ])
    line = opencode_lane.usage_line(settings, usage_fn=lambda s: _reading(10, weekly=22),
                                    now=now)
    assert line == "opencode: 3 runs today (AgentFlow 2, RFDGameStudio 1); weekly 22%"


def test_the_usage_line_reads_rows_the_runner_really_appends(tmp_path):
    settings = _settings(tmp_path)
    opencode_agent._record(settings, "AgentFlow", "directive/x", "opencode-go/claude-haiku-5-5",
                           1.0, 10.0, 11.0, "out", True)
    line = opencode_lane.usage_line(settings, usage_fn=lambda s: _reading(10, weekly=None))
    assert line == "opencode: 1 run today (AgentFlow 1); weekly unknown"


def test_the_usage_line_is_silent_while_the_lane_is_off(tmp_path):
    assert opencode_lane.usage_line(_settings(tmp_path, enabled=False),
                                    usage_fn=lambda s: _reading(10)) is None


def test_the_beat_report_prints_the_opencode_line(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    monkeypatch.setattr(opencode_lane, "usage_line", lambda s: "opencode: 0 runs today; weekly 5%")
    assert beat_report._opencode_line(settings) == "opencode: 0 runs today; weekly 5%"
    fake = SimpleNamespace(swarm=lambda: {"install": "here", "self": {}, "peers": {}},
                           mail_new=lambda: [], dead=lambda: [], decisions=lambda: [],
                           git=lambda repo, *a: (-1, ""),
                           opencode=lambda: beat_report._opencode_line(settings))
    assert "opencode: 0 runs today; weekly 5%" in beat_report.render(settings, fake).splitlines()
    fake.opencode = lambda: None
    assert not any(line.startswith("opencode:")
                   for line in beat_report.render(settings, fake).splitlines())


# --- dispatched mode: the harness writes the row's status --------------------------


def _git_seam(commits="2", porcelain="", push_rc=0):
    calls = []

    def git(cwd, *args):
        calls.append(args)
        if args[:2] == ("rev-list", "--count"):
            return 0, commits
        if args[0] == "status":
            return 0, porcelain
        if args[0] == "push":
            return push_rc, "" if push_rc == 0 else "rejected"
        if args[0] == "rev-parse" and "--git-common-dir" in args:
            return 0, "/ws/AgentFlow/.git\n"
        return 0, ""
    return git, calls


def _finish(tmp_path, result, **git_kw):
    git, calls = _git_seam(**git_kw)
    writes = []
    seams = SimpleNamespace(git=git, set_status=lambda *a, **k: writes.append((a, k)) or {})
    code = opencode_lane.finish_dispatched(
        _settings(tmp_path), tmp_path / "wt", "Auto_x.md", result, branch="directive/x",
        head_before="abc", seams=seams, out=lambda line: None)
    return code, writes, calls


def _result(ok=True, reason="ok"):
    return opencode_agent.RunResult(ok, reason, "opencode-go/claude-haiku-5-5", 12.0, 10.0,
                                    11.0, "done", 0 if ok else 1)


def test_a_committed_run_is_published_and_reported_review(tmp_path):
    code, writes, calls = _finish(tmp_path, _result())
    assert code == 0
    assert ("push", "-u", "origin", "directive/x") in calls
    (args, kw), = writes
    assert args == ("AgentFlow", "Auto_x.md", "Review", "In progress")
    assert kw["branch"] == "directive/x" and "2 commits" in kw["note"]


def test_a_run_without_commits_or_a_refusal_is_blocked(tmp_path):
    code, writes, calls = _finish(tmp_path, _result(), commits="0")
    assert code == 1 and writes[0][0][2] == "Blocked"
    assert not any(c[0] == "push" for c in calls)
    code, writes, _ = _finish(tmp_path, _result(False, opencode_agent.USAGE_REFUSED))
    assert writes[0][0][2] == "Blocked" and "refused" in writes[0][1]["note"]


# --- the verb -----------------------------------------------------------------------


def test_the_drain_verb_passes_limit_and_dry_run(monkeypatch):
    from agentflow_loop import cli
    from agentflow_loop.cli_commands import opencode as opencode_cmd
    seen = {}
    monkeypatch.setattr(opencode_cmd, "load_settings", lambda: SimpleNamespace())
    monkeypatch.setattr(opencode_lane, "drain",
                        lambda settings, **kw: seen.update(kw) or 0)
    assert cli.main(["opencode", "drain", "--limit", "2", "--dry-run"]) == 0
    assert seen == {"limit": 2, "dry_run": True}


def test_run_with_directive_reports_the_rows_status(tmp_path, monkeypatch):
    from agentflow_loop import cli
    from agentflow_loop.cli_commands import opencode as opencode_cmd
    prompt = tmp_path / "p.prompt.md"
    prompt.write_text("do it", encoding="utf-8")
    seen = {}
    monkeypatch.setattr(opencode_cmd, "load_settings", lambda: SimpleNamespace())
    monkeypatch.setattr(opencode_agent, "run", lambda *a, **k: _result())
    monkeypatch.setattr(opencode_lane, "run_seams", lambda: "SEAMS")
    monkeypatch.setattr(opencode_lane, "start_dispatched", lambda wt, s: ("directive/x", "abc"))
    monkeypatch.setattr(opencode_lane, "finish_dispatched",
                        lambda settings, wt, f, result, **kw: seen.update(f=f, **kw) or 0)
    assert cli.main(["opencode", "run", str(tmp_path / "wt"), "--prompt-file", str(prompt),
                     "--directive", "Auto_x.md"]) == 0
    assert seen == {"f": "Auto_x.md", "branch": "directive/x", "head_before": "abc",
                    "seams": "SEAMS"}
