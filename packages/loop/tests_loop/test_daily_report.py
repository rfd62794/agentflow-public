"""test_daily_report.py - fixture silver rows (dicts in silver.FIELDS shape) and fake
followups/mailbox/brief/commit seams; never a real workspace scan."""

import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import daily_report, followups

NOW = datetime(2026, 9, 26, 12, 0)


def row(repo="AgentFlow", directive="A_Directive.md", started="2026-09-26 08:00",
        outcome="review", accepted=True, cause=None, merged=False, minutes=45.0,
        ended="2026-09-26 09:00"):
    """One silver row: every key of silver.FIELDS, fixture values the sections use."""
    return {
        "attempt_id": f"{repo}/{directive}@{started}", "repo": repo,
        "directive": directive, "install": "personal-laptop", "agent": "devin-laptop",
        "model": "swe-2-high", "agent_type": "builder", "lane": "", "started": started,
        "ended": ended, "minutes": minutes, "outcome": outcome, "cause": cause,
        "accepted": accepted, "directive_chars": 1200, "sandbox_needs": [],
        "check_command": "uv run pytest", "session_id": "sess-1",
        "first_tool_calls": [], "refused": [], "tool_calls": 40,
        "tokens_in": 100, "tokens_out": 200, "merged": merged, "gaps": [],
    }


def blocked(directive, started, cause="refused", **kw):
    return row(directive=directive, started=started, outcome="blocked",
               accepted=None, cause=cause, merged=False, **kw)


def fixture_rows():
    """Oldest first, like silver.rows: one attempt per outcome - review+accepted (merged,
    first-try), review+bounced (two attempts), blocked with a known cause, killed."""
    return [
        row(directive="E_Directive.md", started="2026-09-22 09:00", minutes=120.0,
            merged=True),                                        # first-try, merged (7d)
        row(directive="D_Directive.md", started="2026-09-23 09:00", outcome="killed",
            accepted=None, cause="stalled"),                     # killed (7d)
        blocked("C_Directive.md", "2026-09-24 09:00"),           # refused (7d)
        row(started="2026-09-26 08:00", merged=True),            # first-try, merged (24h)
        row(directive="B_Directive.md", started="2026-09-26 09:00", accepted=False,
            minutes=30.0),                                       # bounced out of Review
        blocked("B_Directive.md", "2026-09-26 10:00"),           # the retry: refused (24h)
    ]


def seams_for(rows):
    """The seams namespace build()/run_and_publish() consume: a canned rows() plus record-
    everything fakes for the write side."""
    calls = []
    sm = SimpleNamespace(
        rows=lambda ws, sm_, since=None: calls.append(("rows", since)) or [
            r for r in rows if not since or str(r["started"])[:10] >= since],
        settings=None,
        commit=lambda repo_root, path, msg: calls.append(
            ("commit", Path(path).name, msg)) or "abc1234",
        brief=lambda path, source, text: calls.append(("brief", source, text)),
        mail=lambda settings, text: calls.append(("mail", text)) or 42,
        load_followups=followups.load,
        add_followup=followups.add,
        promote_followups=followups.promote,
    )
    return sm, calls


def settings_for(tmp_path, report=None):
    sd = tmp_path / "state"
    return SimpleNamespace(
        name="test-install", workspace=tmp_path / "ws", state_dir=sd,
        brief_file=sd / "brief.md", source=tmp_path / "agentflow.toml",
        log_file=sd / "agentflow.log", report=report or {})


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """The checkout the report is written into (docs/reports/daily/, FOLLOWUPS.md,
    docs/directives/) - patched off the real REPO_ROOT."""
    root = tmp_path / "repo"
    (root / "docs" / "directives").mkdir(parents=True)
    monkeypatch.setattr(daily_report, "REPO_ROOT", root)
    return root


def build(rows, tmp_path, seams=None, **kw):
    calls = None
    if seams is None:
        seams, calls = seams_for(rows)
    if "settings" in kw:
        seams.settings = kw.pop("settings")
    report = daily_report.build(tmp_path, NOW,
                                since_24h=NOW - timedelta(hours=24),
                                since_7d="2026-09-19", seams=seams, **kw)
    return report, calls


# --- §4.1 sections ---------------------------------------------------------------------------


def test_build_computes_every_section_with_one_silver_call(tmp_path):
    report, calls = build(fixture_rows(), tmp_path)
    assert calls == [("rows", "2026-09-19")]          # one scan; the 24h view is a slice
    assert report.date == "2026-09-26"
    assert report.dispatches_24h == 3 and report.dispatches_7d == 6
    assert report.directives_24h == 2 and report.directives_7d == 5
    # first-try = exactly one attempt, accepted: A (24h), A + E (7d); the bounced
    # B_Directive pair does not count.
    assert report.first_try_24h == 1 and report.first_try_7d == 2
    assert report.merges_24h == 1 and report.merges_7d == 2
    assert report.causes_7d == (("refused", 2), ("stalled", 1))
    assert report.cause_examples["refused"][0] == "AgentFlow/B_Directive.md 2026-09-26"
    # median minutes to Review over the window's judged review rows: 30, 45, 120 -> 45
    assert report.time_to_review == (("AgentFlow", 45, 3),)


def test_render_markdown_keeps_the_directive_section_order(tmp_path, monkeypatch):
    monkeypatch.setattr(daily_report, "_try_import", lambda name: None)   # the gap path
    report, _ = build(fixture_rows(), tmp_path)
    text = daily_report.render_markdown(report)
    assert text.startswith("# Daily harness report — 2026-09-26")
    heads = [l for l in text.splitlines() if l.startswith("## ")]
    assert heads == ["## Dispatches", "## Time to Review", "## Time in Review",
                     "## Failure causes", "## Evals", "## Merges",
                     "## Delegate authority", "## WIP limits",
                     "## Lint findings", "## Stale Blocked", "## Overnight",
                     "## Queue health", "## Focus", "## Human signal (7d)",
                     "## Alert triage", "## Gaps"]
    assert "24h: 3 dispatches across 2 directives; first-try 1/2 (50%)" in text
    assert "refused 2" in text and "stalled 1" in text
    assert "AgentFlow: median 45 min to Review (3 judged, 7d)" in text


def test_missing_wip_and_lint_are_named_gaps_not_silent_omissions(tmp_path, monkeypatch):
    monkeypatch.setattr(daily_report, "_try_import", lambda name: None)
    report, _ = build(fixture_rows(), tmp_path)
    assert report.time_in_review is None and report.wip_status is None
    assert report.stale_blocked is None and report.lint_errors is None
    assert report.focus is None and report.delegate is None
    assert report.overnight is None
    assert len(report.gaps) == 6
    text = daily_report.render_markdown(report)
    # "zero" and "couldn't measure" read differently
    assert "unavailable - WIP_Limits_Directive.md not yet merged" in text
    assert "unavailable - Directive_Linter_Directive.md not yet merged" in text
    assert "unavailable - Focus_Levels_Admission_Directive.md not yet merged" in text


def test_wip_and_lint_sections_fill_when_the_sibling_modules_import(tmp_path, monkeypatch):
    def finding(name, level="error"):
        return SimpleNamespace(path=Path(name), line=1, code="x-code",
                               message="m", level=level)
    f1, f2, f3 = finding("A_Directive.md"), finding("B_Directive.md"), \
        finding("B_Directive.md", level="warning")
    fake_lint = SimpleNamespace(
        lint_all=lambda ws, protected=frozenset(), seams=None: [
            SimpleNamespace(path=Path("A_Directive.md"), findings=[f1], errors=[f1]),
            SimpleNamespace(path=Path("B_Directive.md"), findings=[f2, f3], errors=[f2]),
            SimpleNamespace(path=Path("C_Directive.md"), findings=[], errors=[])])
    fake_wip = SimpleNamespace(
        report_sections=lambda settings_, repos, ws, now, since, protected,
                               seams, gaps: (
            (("AgentFlow", 20.0, 3),),
            ("AgentFlow: review 5/3 (over), in-progress 1/1 (under)",),
            ({"repo": "AgentFlow", "file": "Old_Directive.md", "since": "2026-09-19",
              "days": 7, "note": "blocked on a refused command",
              "suggestion": "rewrite"},)))
    monkeypatch.setattr(daily_report, "_try_import",
                        lambda name: {"agentflow_loop.wip": fake_wip,
                                      "agentflow_loop.directive_lint": fake_lint,
                                      "agentflow_loop.directive_lint_baseline": None,
                                      "agentflow_loop.free_shadow_replay": None}[name])
    report, _ = build(fixture_rows(), tmp_path, settings=settings_for(tmp_path))
    assert report.gaps == ()
    assert report.time_in_review == (("AgentFlow", 20.0, 3),)
    assert report.wip_status == \
        ("AgentFlow: review 5/3 (over), in-progress 1/1 (under)",)
    assert report.stale_blocked[0]["file"] == "Old_Directive.md"
    assert report.lint_errors == 2 and report.lint_warnings == 1
    assert report.lint_worst == (("A_Directive.md", 1), ("B_Directive.md", 1))
    text = daily_report.render_markdown(report)
    assert "2 error(s), 1 warning(s) across the queue" in text
    assert "Old_Directive.md: blocked 7d" in text


def test_lint_without_a_baseline_reports_totals_only(tmp_path, monkeypatch):
    """2026-10-04 main regression: the lint_new_* fields lived only inside the
    baseline-present branch, so the no-baseline path hit UnboundLocalError
    building the Report. No baseline -> fields stay None -> totals line."""
    def finding(name, level="error"):
        return SimpleNamespace(path=Path(name), line=1, code="x-code",
                               message="m", level=level)
    fake_lint = SimpleNamespace(
        lint_all=lambda ws, protected=frozenset(), seams=None: [
            SimpleNamespace(path=Path("A_Directive.md"),
                            findings=[finding("A_Directive.md")],
                            errors=[finding("A_Directive.md")])])
    no_baseline = SimpleNamespace(
        partition=lambda results: SimpleNamespace(
            baseline_seen=False, new=[], baselined=0, fixed=0))
    monkeypatch.setattr(
        daily_report, "_try_import",
        lambda name: {"agentflow_loop.directive_lint": fake_lint,
                      "agentflow_loop.directive_lint_baseline": no_baseline}
        .get(name))
    report, _ = build(fixture_rows(), tmp_path, settings=settings_for(tmp_path))
    assert report.lint_errors == 1
    assert report.lint_new_errors is None and report.lint_baselined is None
    assert "1 error(s), 0 warning(s) across the queue" in \
        daily_report.render_markdown(report)


# --- Focus section (hyper-focus spec §2.6) ----------------------------------------------------


def focus_settings(tmp_path, focus="Fam"):
    """Install settings with a board whose focus project owns folder `FamRepo`
    while project Other owns `OtherRepo`; focus=None means nothing focused."""
    st = settings_for(tmp_path)
    st.board_file = tmp_path / "projects.yaml"
    st.board_file.write_text(
        (f"focus: {focus}\n" if focus else "")
        + "projects:\n"
        + "  - {name: Fam, tier: active, repo: me/FamRepo}\n"
        + "  - {name: Other, tier: active, repo: me/OtherRepo}\n",
        encoding="utf-8")
    st.board_focus_local = ()
    st.state_dir.mkdir(parents=True, exist_ok=True)
    return st


def outcome(repo, step, result, at, **kw):
    row = {"repo": repo, "step": step, "kind": "tests", "size": "S",
           "agent": "devin", "result": result, "minutes": 30, "at": at}
    row.update(kw)
    return row


def test_the_focus_section_reports_only_the_family(tmp_path):
    st = focus_settings(tmp_path)
    (st.state_dir / "propel_outcomes.jsonl").write_text("\n".join(
        json.dumps(r) for r in [
            outcome("FamRepo", "M1.1", "merged", "2026-09-25T10:00:00"),
            outcome("OtherRepo", "M9.1", "merged", "2026-09-25T11:00:00"),
            outcome("FamRepo", "M1.2", "blocked", "2026-09-24T10:00:00"),
            outcome("OtherRepo", "M9.2", "circuit-broken", "2026-09-25T12:00:00"),
        ]) + "\n", encoding="utf-8")
    report, _ = build(fixture_rows(), tmp_path, settings=st)
    # family rows only: FamRepo's latest ledger row, its blocker, and the
    # family's own 7d throughput - OtherRepo never reaches a line
    assert report.focus == (
        "focus: Fam (level soft)",
        "FamRepo: latest step M1.2 blocked (2026-09-24)",
        "blocked: FamRepo step M1.2 blocked (2026-09-24)",
        "throughput (7d): 2 step outcome(s), 1 merged")
    section = daily_report.render_markdown(report).split("## Focus", 1)[1]
    assert "focus: Fam (level soft)" in section
    assert "OtherRepo" not in section


def test_the_focus_section_says_off_when_nothing_is_focused(tmp_path):
    st = focus_settings(tmp_path, focus=None)
    report, _ = build(fixture_rows(), tmp_path, settings=st)
    assert report.focus == ("focus: off - nothing is focused",)


def test_the_focus_section_names_an_empty_ledger_without_a_gap(tmp_path):
    st = focus_settings(tmp_path)                            # no propel_outcomes.jsonl
    report, _ = build(fixture_rows(), tmp_path, settings=st)
    assert report.focus == ("focus: Fam (level soft)",
                            "no roadmap step outcomes recorded for the family")


def test_the_focus_section_is_a_gap_not_a_crash_when_it_raises(tmp_path, monkeypatch):
    from agentflow_loop import focus_state
    monkeypatch.setattr(focus_state, "load_board",
                        lambda s: (_ for _ in ()).throw(RuntimeError("board corrupt")))
    report, _ = build(fixture_rows(), tmp_path, settings=focus_settings(tmp_path))
    assert report.focus is None
    assert any("focus section" in g for g in report.gaps)
    assert report.dispatches_7d == 6          # everything else still built


# --- Evals section (eval-signal, 2026-09-27) --------------------------------------------------


def eval_trial(config, resolved, ts="2026-09-26T09:00:00-04:00", **kw):
    """One evals.jsonl-shaped record: refused=0 by default (a fully-signaled trial), so a
    False here is "unresolved" not "unknown" - matching what a real record from
    Eval_Trial_Rules_And_Refusals_Directive-era eval_run.py looks like."""
    row = {"task": kw.pop("task", "t"), "config": config, "resolved": resolved,
          "refused": 0, "credits": 1.0, "minutes": 5.0, "exit": 0, "note": "", "ts": ts}
    row.update(kw)
    return row


def test_evals_section_shows_fair_pass1_and_top_infra_reason_within_7d(tmp_path):
    records = (
        [eval_trial("devin", True, task=f"t{i}") for i in range(3)]
        + [eval_trial("devin", False, task=f"t{i}") for i in range(2)]           # unresolved
        + [eval_trial("devin", False, task="r1", refused=1)]                    # infra
        + [eval_trial("devin", False, task="r2", refused=0,
                      note="timed out after 60 min")]                          # infra
        + [eval_trial("devin", True, task="old",
                      ts="2026-09-01T09:00:00-04:00")]                          # outside 7d
    )
    seams, _ = seams_for(fixture_rows())
    seams.eval_records = lambda: records
    report, _ = build(fixture_rows(), tmp_path, seams=seams)
    [row] = report.eval_rows
    assert row["config"] == "devin" and row["trials"] == 7      # the old-ts one is excluded
    assert row["fair_trials"] == 5 and row["infra_lost"] == 2
    assert row["pass1"] == "60% [23%-88%]"
    assert report.eval_top_infra in ("refused (1x)", "timeout (1x)")
    text = daily_report.render_markdown(report)
    assert "## Evals" in text
    assert "devin: 7 trials (7d), fair pass@1 60% [23%-88%], infra-lost 2" in text
    assert "top infra-death reason:" in text


def test_evals_section_says_not_enough_fair_trials_below_the_floor(tmp_path):
    records = [eval_trial("devin", True, task="t1"), eval_trial("devin", False, task="t2")]
    seams, _ = seams_for(fixture_rows())
    seams.eval_records = lambda: records
    report, _ = build(fixture_rows(), tmp_path, seams=seams)
    [row] = report.eval_rows
    assert row["pass1"] == "not enough fair trials yet (2)"
    assert "not enough fair trials yet (2)" in daily_report.render_markdown(report)


def test_evals_section_with_no_trials_names_it_plainly(tmp_path):
    seams, _ = seams_for(fixture_rows())
    seams.eval_records = lambda: []
    report, _ = build(fixture_rows(), tmp_path, seams=seams)
    assert report.eval_rows == () and report.eval_top_infra is None
    assert "no eval trials in the last 7 days" in daily_report.render_markdown(report)


def test_evals_section_is_best_effort_and_never_raises(tmp_path):
    """A broken eval_records seam (a corrupt ledger, a bad path) is a named gap, not a
    crash - the rest of the report still builds, same posture as the wip/lint sections."""
    seams, _ = seams_for(fixture_rows())
    seams.eval_records = lambda: (_ for _ in ()).throw(RuntimeError("ledger unreadable"))
    report, _ = build(fixture_rows(), tmp_path, seams=seams)
    assert report.eval_rows == () and report.eval_top_infra is None
    assert any("Evals: could not read the eval ledger" in g for g in report.gaps)
    assert report.dispatches_7d == 6           # everything else still built


# --- the dog-food loop ------------------------------------------------------------------------


def test_a_cause_one_below_the_threshold_files_no_followup(tmp_path, repo):
    rows = [blocked("X_Directive.md", "2026-09-24 08:00"),
            blocked("Y_Directive.md", "2026-09-25 08:00")]         # refused x2, threshold 3
    seams, _ = seams_for(rows)
    out = daily_report.run_and_publish(settings_for(tmp_path), NOW, seams)
    assert out["actions"] == []
    assert followups.load(repo / "docs" / "FOLLOWUPS.md") == []
    assert not list((repo / "docs" / "directives").glob("*.md"))


def test_a_cause_at_the_threshold_files_then_promotes_to_a_draft(tmp_path, repo):
    rows = [blocked("X_Directive.md", "2026-09-22 08:00"),
            blocked("Y_Directive.md", "2026-09-24 08:00"),
            blocked("Z_Directive.md", "2026-09-26 08:00")]         # refused x3 = threshold
    seams, _ = seams_for(rows)
    settings = settings_for(tmp_path)
    out = daily_report.run_and_publish(settings, NOW, seams)
    # Step A filed one followup; Step B promoted it - the same run it crossed, per §4.3
    assert any(a.startswith('filed F1: "refused"') for a in out["actions"])
    assert any("-> Daily_Report_Refused_Directive.md (Draft)" in a for a in out["actions"])
    items = followups.load(repo / "docs" / "FOLLOWUPS.md")
    assert len(items) == 1 and items[0].closed
    assert items[0].where == "Daily_Report_Refused_Directive.md"
    assert items[0].actor == "agentflow-report"
    assert '"refused" is a recurring dispatch failure cause (3x in 7d)' in items[0].text
    assert "(source: daily report 2026-09-26)" in items[0].text
    # the Draft-only guarantee: promote's own output is Status: Draft, nothing else
    draft = repo / "docs" / "directives" / "Daily_Report_Refused_Directive.md"
    text = draft.read_text(encoding="utf-8")
    assert "| Status | Draft |" in text
    for other in ("| Status | Queued |", "| Status | Approved |", "| Status | Done |"):
        assert other not in text
    assert 'Daily report: reduce "refused" dispatch failures' in text
    assert '"refused" is a recurring dispatch failure cause' in text
    # the promotion is recorded, so a later run never promotes this cause again
    state = json.loads(
        (settings.state_dir / "daily_report.json").read_text(encoding="utf-8"))
    assert state["promoted"]["refused"] == "Daily_Report_Refused_Directive.md"


def test_step_b_promotes_a_cause_step_a_did_not_file(tmp_path, repo):
    """refused is rank 3 by count: no Step-A followup, but at the threshold - Step B files
    one itself and promotes it."""
    rows = ([blocked(f"S{i}_Directive.md", "2026-09-20 08:00", cause="stalled")
             for i in range(4)]
            + [blocked(f"P{i}_Directive.md", "2026-09-21 08:00", cause="process_died")
               for i in range(4)]
            + [blocked(f"R{i}_Directive.md", "2026-09-22 08:00") for i in range(3)])
    seams, _ = seams_for(rows)
    out = daily_report.run_and_publish(settings_for(tmp_path), NOW, seams)
    drafts = sorted(p.name for p in (repo / "docs" / "directives").glob("*.md"))
    assert drafts == ["Daily_Report_Process_Died_Directive.md",
                      "Daily_Report_Refused_Directive.md",
                      "Daily_Report_Stalled_Directive.md"]
    items = followups.load(repo / "docs" / "FOLLOWUPS.md")
    assert len(items) == 3 and all(i.closed for i in items)


def test_a_cause_a_directive_already_tracks_is_left_alone(tmp_path, repo):
    (repo / "docs" / "directives" / "Refused_Commands_Directive.md").write_text(
        "# Reduce refused-command failures\n\nThe word refused appears here.\n",
        encoding="utf-8")
    rows = [blocked(f"R{i}_Directive.md", "2026-09-22 08:00") for i in range(3)]
    seams, _ = seams_for(rows)
    out = daily_report.run_and_publish(settings_for(tmp_path), NOW, seams)
    assert out["actions"] == []
    assert followups.load(repo / "docs" / "FOLLOWUPS.md") == []
    assert list((repo / "docs" / "directives").glob("*.md")) == [
        repo / "docs" / "directives" / "Refused_Commands_Directive.md"]


def test_an_open_followup_naming_the_cause_is_promoted_not_duplicated(tmp_path, repo):
    fu = repo / "docs" / "FOLLOWUPS.md"
    followups.add(fu, 'seen "refused" twice this week already', "claude",
                  NOW - timedelta(days=2))
    rows = [blocked(f"R{i}_Directive.md", "2026-09-22 08:00") for i in range(3)]
    seams, _ = seams_for(rows)
    out = daily_report.run_and_publish(settings_for(tmp_path), NOW, seams)
    items = followups.load(fu)
    assert len(items) == 1                                   # no second filing
    assert items[0].closed and items[0].where == "Daily_Report_Refused_Directive.md"
    assert items[0].text == 'seen "refused" twice this week already'


# --- publish: file, commit, brief, mail, idempotency ------------------------------------------


def test_publish_writes_commits_and_notifies(tmp_path, repo):
    seams, calls = seams_for(fixture_rows())
    out = daily_report.run_and_publish(settings_for(tmp_path), NOW, seams)
    path = Path(out["path"])
    assert path == repo / "docs" / "reports" / "daily" / "2026-09-26.md"
    assert path.exists() and out["committed"] == "abc1234"
    assert ("commit", "2026-09-26.md", "Daily report 2026-09-26") in calls
    assert ("brief", "daily-report", out["summary"]) in calls
    assert ("mail", f"{out['summary']} - docs/reports/daily/2026-09-26.md") in calls
    assert out["summary"].startswith("daily report 2026-09-26: 6 dispatches (7d)")
    assert path.read_text(encoding="utf-8").startswith("# Daily harness report")


def test_a_second_publish_the_same_day_is_a_noop(tmp_path, repo):
    settings = settings_for(tmp_path)
    rows = [blocked(f"R{i}_Directive.md", "2026-09-22 08:00") for i in range(3)]
    seams, calls = seams_for(rows)
    daily_report.run_and_publish(settings, NOW, seams)
    commits = [c for c in calls if c[0] == "commit"]
    out = daily_report.run_and_publish(settings, NOW, seams)
    assert out["skipped"] == "2026-09-26.md already written (force regenerates)"
    assert [c for c in calls if c[0] == "commit"] == commits   # nothing else committed
    # force rebuilds the file but never double-promotes the recorded cause
    daily_report.run_and_publish(settings, NOW, seams, force=True)
    assert len(list((repo / "docs" / "directives").glob("Daily_Report_*.md"))) == 1


def test_a_notification_failure_never_blocks_the_commit(tmp_path, repo):
    seams, _ = seams_for(fixture_rows())
    seams.brief = lambda *a: (_ for _ in ()).throw(RuntimeError("brief is down"))
    seams.mail = lambda *a: (_ for _ in ()).throw(RuntimeError("mail is down"))
    settings = settings_for(tmp_path)
    out = daily_report.run_and_publish(settings, NOW, seams)
    assert Path(out["path"]).exists() and out["committed"] == "abc1234"
    assert out["brief"].startswith("failed") and out["mail"].startswith("failed")
    # and the failure was logged the way every other pulse level logs its own
    assert "daily report:" in settings.log_file.read_text(encoding="utf-8")


def test_claude_runs_count_by_lane(tmp_path):
    """Claude_Model_Lanes §3.5: claude dispatch attempts tally by lane in each
    window; a pre-lanes record still names its lane through the model slug."""
    h = row(directive="H_Directive.md", started="2026-09-26 08:00")
    h.update(agent="claude-laptop", lane="haiku", model="claude-haiku-4-5-20251001")
    s = row(directive="S_Directive.md", started="2026-09-22 08:00")
    s.update(agent="claude", lane="sonnet", model="claude-sonnet-5")
    o = row(directive="O_Directive.md", started="2026-09-21 08:00")
    o.update(agent="claude-tower", model="claude-opus-5-5")     # no lane key: slug names it
    report, _ = build([h, s, o], tmp_path)
    assert report.claude_lanes_24h == (("haiku", 1),)
    assert dict(report.claude_lanes_7d) == {"haiku": 1, "sonnet": 1, "opus": 1}
    text = daily_report.render_markdown(report)
    assert "claude lanes" in text and "1 haiku" in text
